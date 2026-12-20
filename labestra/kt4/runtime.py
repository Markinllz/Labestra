"""One execution budget, cancellable async generations and recorded tool calls."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
import inspect
import json
import time

from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from labestra.llm import Completion, CompletionFailure, input_bound
from labestra.schemas import Fragment, Source, ToolError, ToolFailure
from labestra.workflow_runtime import Runtime, StopRun, serial
from .contracts import ModelReply
from .replay import clean


class ZeroCostRetry(ToolFailure):
    """Retry only when the adapter explicitly confirms no charge."""


class ExecutionRuntime(Runtime):
    structured_validation = True

    def __init__(self, *args, telemetry, recording, replay=None, prompt_texts=None,
                 prompt_clients=None, allow_holdout=False, structured_output='json_object', **kwargs):
        if replay:
            kwargs['clock'] = replay.clock
        super().__init__(*args, **kwargs)
        self.telemetry, self.recording, self.replay = telemetry, recording, replay
        self.prompt_texts, self.prompt_clients = prompt_texts, prompt_clients or {}
        self.allow_holdout, self.structured_output = allow_holdout, structured_output
        if structured_output not in ('json_object', 'json_schema'):
            raise ValueError('Unsupported structured output mode')
        self.prompt_name = None
        self.ttfts, self.generations = [], []
        self.human_wait_seconds = 0.

    def input_bound(self, messages):
        bound = input_bound(messages)
        if self.structured_output == 'json_schema':
            from .response_schema import PlanResponse, AnswerResponse
            bound += 128 + max(len(json.dumps(cls.model_json_schema(), ensure_ascii=False).encode())
                               for cls in (PlanResponse, AnswerResponse))
        return bound

    def snapshot(self):
        return {'steps': self.steps, 'llm_calls': self.llm_calls,
                'search_calls': self.search_calls, 'read_calls': self.read_calls,
                'usage': asdict(self.usage()), 'measurement_complete': self.measurement_complete,
                'duration_seconds': self.duration}

    def emit(self, name, inputs=None, output=None, **kwargs):
        super().emit(name, clean(inputs), clean(output), **kwargs)
        # State/validation events belong to the same trace, including reference IDs.
        with self.telemetry.span(name, {'input': serial(inputs), 'state': self.snapshot()}) as obs:
            obs.update(output=serial(output), metadata={'event_type': kwargs.get('kind', 'state')})

    def _reserve(self, kind, timeout, input_tokens=0, output_tokens=0):
        try:
            return super()._reserve(kind, timeout, input_tokens, output_tokens)
        except StopRun as exc:
            self.emit('reservation_rejected', inputs={
                'operation': kind, 'input_tokens': input_tokens, 'output_tokens': output_tokens,
                'timeout_seconds': timeout}, output={'status': exc.status, 'reason': exc.reason})
            raise

    def tool(self, name, operation, inputs, *, timeout, kind='search'):
        request = serial(inputs)
        def invoke():
            start = self.clock()
            with self.telemetry.span(name, {'arguments': request, 'state_read': self.snapshot()}, kind='tool') as obs:
                try:
                    if self.replay:
                        call = self.replay.consume(kind='tool', name=name, request=request)
                        if call.error:
                            raise ToolFailure(ToolError(**call.error))
                        cls = Source if name == 'search_sources' else Fragment
                        result = [cls(**row) for row in call.response]
                    else:
                        result = operation()
                    self.recording.add('tool', name, request, serial(result), duration=self.clock() - start)
                    obs.update(output={'result': serial(result), 'state_write': self.snapshot()})
                    return result
                except ToolFailure as exc:
                    self.recording.add('tool', name, request, error=asdict(exc.error), duration=self.clock() - start)
                    raise
                except Exception as exc:
                    if self.replay:
                        raise
                    error = ToolError('tool_exception', 'tool_exception', False)
                    self.recording.add('tool', name, request, error=asdict(error), duration=self.clock() - start)
                    raise ToolFailure(error) from None
        return super().tool(name, invoke, inputs, timeout=timeout, kind=kind)

    async def _invoke(self, model, messages, settings):
        if self.replay:
            call = self.replay.consume(kind='model', name=self.prompt_name, request=settings)
            if call.error:
                data = call.error
                if data['code'] in ('user_cancelled', 'timeout_seconds'):
                    self._unknown()
                    raise StopRun('cancelled' if data['code'] == 'user_cancelled' else 'budget_exceeded', data['code'])
                completion = ModelReply(**data['completion']) if data.get('completion') else None
                raise CompletionFailure(data['code'], data['retryable'],
                                        usage_known_zero=data['usage_known_zero'], completion=completion)
            return ModelReply(**call.response)
        if self.structured_output == 'json_schema':
            from .response_schema import PlanResponse, AnswerResponse
            model.response_schema = (PlanResponse if self.prompt_name == 'plan' else AnswerResponse).model_json_schema()
        invocation = model.complete(messages, max_tokens=settings['max_tokens'],
                                    temperature=settings['temperature'], timeout=settings['timeout'])
        if not inspect.isawaitable(invocation):
            if self.mode != 'fixture':
                raise StopRun('failed', 'async_model_required')
            return invocation
        task = asyncio.create_task(invocation)
        try:
            while not task.done():
                self.checkpoint()
                await asyncio.wait({task}, timeout=.02)
            return await task
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    def _account(self, reply, obs):
        complete = (isinstance(reply, Completion) and all(type(v) is int and v >= 0
                         for v in (reply.input_tokens, reply.output_tokens)))
        if reply is not None:
            ttft = getattr(reply, 'ttft_seconds', None)
            self.ttfts.append(ttft)
            info = asdict(reply)
            self.generations.append(info)
            obs.update(output=info, metadata={'model_version': reply.model_version,
                       'usage_complete': complete, 'state_write': self.snapshot()})
            if ttft is not None:
                start = datetime.fromisoformat(obs.row['started_at_utc'])
                obs.update(completion_start_time=start + timedelta(seconds=ttft))
        else:
            self.ttfts.append(None)
        if complete:
            self.input_tokens += reply.input_tokens
            self.output_tokens += reply.output_tokens
            cost_in = reply.input_tokens * self.rate_in / 1000
            cost_out = reply.output_tokens * self.rate_out / 1000
            self.cost += cost_in + cost_out
            fields = {'usage_details': {'input': reply.input_tokens, 'output': reply.output_tokens}}
            if self.limits.currency == 'USD':
                fields['cost_details'] = {'input': float(cost_in), 'output': float(cost_out)}
            obs.update(**fields, metadata={'model_version': reply.model_version,
                'usage_complete': True, 'state_write': self.snapshot()})
        return complete

    async def _retry_sleep(self, seconds):
        start = self.clock()
        if self.replay:
            call = self.replay.consume(kind='interaction', name='retry_backoff', request={'seconds': seconds})
            if call.error:
                raise StopRun(call.error['status'], call.error['code'])
        else:
            await asyncio.sleep(seconds)
        try:
            self.checkpoint()
        except StopRun as exc:
            self.recording.add('interaction', 'retry_backoff', {'seconds': seconds},
                               error={'status': exc.status, 'code': exc.reason}, duration=self.clock() - start)
            raise
        self.recording.add('interaction', 'retry_backoff', {'seconds': seconds}, duration=self.clock() - start)

    async def allm(self, model, messages, *, max_tokens, temperature, timeout):
        if model.mode != self.mode:
            raise StopRun('failed', 'model_mode_mismatch')
        bound = self.input_bound(messages)
        retryer = AsyncRetrying(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=.25, max=1.),
            retry=retry_if_exception_type(ZeroCostRetry), reraise=True,
            sleep=self._retry_sleep)
        async for attempt in retryer:
            with attempt:
                self._reserve('llm', timeout, bound, max_tokens)
                request = {'model_id': model.model_id, 'messages': messages, 'max_tokens': max_tokens,
                           'temperature': temperature, 'timeout': timeout,
                           'response_format': self.structured_output, 'input_token_bound': bound}
                start = self.clock()
                self.emit('llm', request, kind='started')
                with self.telemetry.span('llm', {'request': request, 'state_read': self.snapshot()},
                        kind='generation', model=model.model_id,
                        model_parameters={'temperature': temperature, 'max_tokens': max_tokens},
                        prompt=self.prompt_clients.get(self.prompt_name)) as obs:
                    try:
                        reply = await self._invoke(model, messages, request)
                        self.recording.add('model', self.prompt_name, request, serial(reply), duration=self.clock() - start)
                        if not self._account(reply, obs):
                            self._unknown()
                            raise StopRun('failed', 'usage_unknown')
                        self.emit('llm', output=asdict(reply), kind='succeeded', duration=self.clock() - start)
                        self.checkpoint()
                        if reply.input_tokens > bound or reply.output_tokens > max_tokens:
                            raise StopRun('failed', 'provider_exceeded_reservation')
                        return reply.text
                    except CompletionFailure as exc:
                        measured = self._account(exc.completion, obs)
                        error = {'code': exc.error.code, 'retryable': exc.error.retryable,
                                 'usage_known_zero': exc.usage_known_zero,
                                 'completion': serial(exc.completion)}
                        self.recording.add('model', self.prompt_name, request, error=error, duration=self.clock() - start)
                        if not measured and not exc.usage_known_zero:
                            self._unknown()
                        self._error('llm', exc.error.code, exc.error.retryable, start)
                        self.checkpoint()
                        # No retry of a known paid generation; no retry with unknown billing.
                        if exc.usage_known_zero and exc.error.retryable:
                            raise ZeroCostRetry(exc.error) from None
                        raise ToolFailure(exc.error) from None
                    except (StopRun, asyncio.CancelledError) as exc:
                        if not self.recording.calls or self.recording.calls[-1]['kind'] != 'model':
                            reason = getattr(exc, 'reason', 'user_cancelled')
                            self.recording.add('model', self.prompt_name, request, error={
                                'code': reason, 'retryable': False, 'usage_known_zero': False,
                                'completion': None}, duration=self.clock() - start)
                            self._unknown()
                        if isinstance(exc, asyncio.CancelledError):
                            raise StopRun('cancelled', 'user_cancelled') from None
                        raise
                    except Exception:
                        if self.replay:
                            raise
                        self._unknown()
                        self.recording.add('model', self.prompt_name, request, error={
                            'code': 'llm_exception', 'retryable': False,
                            'usage_known_zero': False, 'completion': None}, duration=self.clock() - start)
                        self._error('llm', 'llm_exception', False, start)
                        raise StopRun('failed', 'usage_unknown') from None
