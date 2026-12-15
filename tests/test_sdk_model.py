"""Exercise the installed SDK against local SSE fixtures, never the network."""

import asyncio
import json
import traceback
import unittest
from unittest.mock import patch

import httpx2
from openai import AsyncOpenAI as RealAsyncOpenAI

from labestra.kt4.response_schema import parse_plan
from labestra.kt4.sdk_model import SDKModel
from labestra.llm import CompletionFailure


def chunk(content=None, *, finish=None, usage=None, model='provider-model-v1',
          fingerprint=None, choices=True):
    value = {'id': 'completion-id', 'object': 'chat.completion.chunk', 'created': 1,
             'choices': [{'index': 0, 'delta': {'content': content},
                          'finish_reason': finish}] if choices else [],
             'usage': usage}
    if model is not None:
        value['model'] = model
    if fingerprint is not None:
        value['system_fingerprint'] = fingerprint
    return value


class SSEBody(httpx2.AsyncByteStream):
    def __init__(self, chunks, clock):
        self.chunks, self.clock = chunks, clock
        self.closed = False
        self.consumed = 0
        self.started = False
        self.blocked = asyncio.Event()

    async def __aiter__(self):
        if self.started:
            return
        self.started = True
        for value in self.chunks:
            self.clock[0] += 1
            self.consumed += 1
            if isinstance(value, BaseException):
                raise value
            if isinstance(value, asyncio.Event):
                self.blocked.set()
                await value.wait()
                continue
            if isinstance(value, bytes):
                yield value
                continue
            yield ('data: ' + json.dumps(value) + '\n\n').encode()
        yield b'data: [DONE]\n\n'

    async def aclose(self):
        self.closed = True


class SDKModelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.model = SDKModel('requested-alias', 'https://provider.invalid/v1/')
        self.messages = [{'role': 'system', 'text': 'Return JSON.'},
                         {'role': 'user', 'text': 'Вопрос'}]
        self.clock = [100.]
        self.requests = []
        self.clients = []
        self.sdk_options = []

    async def invoke(self, chunks, *, headers=None, status=200, timeout=5,
                     transport_error=None, wait_before_headers=None):
        self.body = SSEBody(chunks, self.clock)
        self.request_started = asyncio.Event()

        async def handler(request):
            self.requests.append(request)
            self.request_started.set()
            if wait_before_headers is not None:
                await wait_before_headers.wait()
            if transport_error is not None:
                raise transport_error
            return httpx2.Response(status, headers=headers or {'content-type': 'text/event-stream'},
                                   stream=self.body)

        def client_factory(**kwargs):
            self.sdk_options.append(kwargs.copy())
            client = RealAsyncOpenAI(**kwargs)
            self.clients.append(client)
            return client

        # Patch the HTTP client, not the SDK parsing/streaming implementation.
        with patch.dict('os.environ', {'LABESTRA_API_KEY': 'synthetic-key'}, clear=True), \
             patch('labestra.kt4.sdk_model.DefaultAsyncHttpxClient',
                   side_effect=lambda **kw: httpx2.AsyncClient(
                       transport=httpx2.MockTransport(handler), **kw)), \
             patch('labestra.kt4.sdk_model.AsyncOpenAI', side_effect=client_factory), \
             patch('labestra.kt4.sdk_model.time', new=type('Clock', (), {
                 'monotonic': lambda _: self.clock[0]})()):
            return await self.model.complete(self.messages, max_tokens=50,
                                             temperature=0, timeout=timeout)

    async def test_explicit_native_schema_is_sent_without_fallback(self):
        from labestra.kt4.response_schema import PlanResponse
        self.model.response_schema = PlanResponse.model_json_schema()
        await self.invoke([chunk('{"action":"plan","text":"Ready"}', finish='stop'),
                           chunk(choices=False, usage={'prompt_tokens': 10, 'completion_tokens': 5})])
        body = json.loads(self.requests[0].content)
        self.assertEqual(body['response_format']['type'], 'json_schema')
        self.assertEqual(body['response_format']['json_schema']['schema'], self.model.response_schema)
        self.assertTrue(body['response_format']['json_schema']['strict'])
        self.assertEqual(len(self.requests), 1)

    async def test_sdk_request_stream_usage_and_metadata(self):
        chunks = [chunk(), chunk(''), chunk('{"action":"plan",'),
                  chunk('"text":"Готово"}'), chunk(finish='stop'),
                  chunk(choices=False, usage={'prompt_tokens': 17, 'completion_tokens': 9,
                                               'total_tokens': 26}, fingerprint='fp-test')]
        result = await self.invoke(chunks, headers={'content-type': 'text/event-stream',
                                                   'x-request-id': 'req-test'})
        self.assertEqual(parse_plan(result.text).text, 'Готово')
        self.assertEqual((result.input_tokens, result.output_tokens), (17, 9))
        self.assertEqual(result.ttft_seconds, 3.)
        self.assertEqual(result.model_version, 'fp-test')
        self.assertEqual(result.provider_request_id, 'req-test')
        self.assertEqual(result.finish_reason, 'stop')
        self.assertEqual(self.body.consumed, len(chunks))
        self.assertTrue(self.body.closed)
        self.assertTrue(self.clients[0].is_closed())
        self.assertEqual(self.sdk_options[0]['max_retries'], 0)
        self.assertFalse(self.clients[0]._client.follow_redirects)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(str(request.url), 'https://provider.invalid/v1/chat/completions')
        self.assertEqual(request.headers['authorization'], 'Bearer synthetic-key')
        payload = json.loads(request.content)
        self.assertEqual(payload['messages'], [
            {'role': 'system', 'content': 'Return JSON.'},
            {'role': 'user', 'content': 'Вопрос'}])
        self.assertEqual(payload['model'], 'requested-alias')
        self.assertEqual(payload['max_tokens'], 50)
        self.assertEqual(payload['temperature'], 0)
        self.assertIs(payload['stream'], True)
        self.assertEqual(payload['stream_options'], {'include_usage': True})
        self.assertEqual(payload['response_format'], {'type': 'json_object'})
        self.assertTrue(all(v == 5 for v in request.extensions['timeout'].values()))
        self.assertEqual(self.messages[0], {'role': 'system', 'text': 'Return JSON.'})

    async def test_missing_usage_and_request_id_remain_unknown(self):
        result = await self.invoke([chunk('{}'), chunk(finish='stop')])
        self.assertIsNone(result.input_tokens)
        self.assertIsNone(result.output_tokens)
        self.assertIsNone(result.provider_request_id)
        self.assertEqual(result.model_version, 'provider-model-v1')

    async def test_missing_provider_model_does_not_use_requested_alias(self):
        result = await self.invoke([chunk('{}', model=None), chunk(finish='stop', model=None)])
        self.assertEqual(result.model_version, 'unreported')

    async def test_usage_snapshots_are_not_summed(self):
        result = await self.invoke([
            chunk('{}', usage={'prompt_tokens': 8, 'completion_tokens': 1, 'total_tokens': 9}),
            chunk(finish='stop'),
            chunk(choices=False, usage={'prompt_tokens': 8, 'completion_tokens': 2, 'total_tokens': 10}),
        ])
        self.assertEqual((result.input_tokens, result.output_tokens), (8, 2))

    async def test_partial_usage_keeps_missing_count_unknown(self):
        result = await self.invoke([
            chunk('{}', finish='stop'),
            chunk(choices=False, usage={'prompt_tokens': 8, 'completion_tokens': None,
                                       'total_tokens': None}),
        ])
        self.assertEqual(result.input_tokens, 8)
        self.assertIsNone(result.output_tokens)

    async def test_invalid_usage_is_not_coerced_to_zero_or_integer(self):
        for value in (-1, True, '9', 1.5):
            with self.subTest(value=value):
                with self.assertRaises(CompletionFailure) as caught:
                    await self.invoke([chunk('{}', finish='stop'), chunk(choices=False, usage={
                        'prompt_tokens': value, 'completion_tokens': 1, 'total_tokens': 2})])
                self.assertEqual(caught.exception.error.code, 'invalid_provider_response')
                self.assertFalse(caught.exception.usage_known_zero)
                self.assertTrue(self.body.closed)

    async def test_whitespace_is_a_nonempty_content_delta(self):
        result = await self.invoke([chunk(), chunk(' '), chunk('{}', finish='stop')])
        self.assertEqual(result.ttft_seconds, 2.)
        self.assertEqual(result.text, ' {}')

    async def test_empty_content_has_no_ttft(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([chunk(), chunk('', finish='stop')])
        self.assertEqual(caught.exception.error.code, 'empty_completion')
        self.assertIsNone(caught.exception.completion.ttft_seconds)

    async def test_incomplete_finish_preserves_final_usage(self):
        for reason in ('length', 'content_filter', None):
            with self.subTest(reason=reason), self.assertRaises(CompletionFailure) as caught:
                await self.invoke([chunk('{', finish=reason), chunk(choices=False, usage={
                    'prompt_tokens': 8, 'completion_tokens': 2, 'total_tokens': 10})])
            self.assertEqual(caught.exception.error.code, 'incomplete_completion')
            self.assertEqual(caught.exception.completion.output_tokens, 2)
            self.assertEqual(caught.exception.completion.finish_reason, reason)

    async def test_missing_key_fails_before_client_creation(self):
        with patch.dict('os.environ', {}, clear=True), \
             patch('labestra.kt4.sdk_model.AsyncOpenAI') as factory, \
             self.assertRaises(CompletionFailure) as caught:
            await self.model.complete(self.messages, max_tokens=10, temperature=0, timeout=1)
        self.assertEqual(caught.exception.error.code, 'credentials_missing')
        self.assertTrue(caught.exception.usage_known_zero)
        factory.assert_not_called()

    async def test_constructing_model_does_not_create_client(self):
        with patch('labestra.kt4.sdk_model.AsyncOpenAI') as factory:
            SDKModel('alias', 'https://provider.invalid/v1')
        factory.assert_not_called()

    async def test_http_errors_do_not_retry_or_expose_provider_text(self):
        for status in (400, 401, 403, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                before = len(self.requests)
                with self.assertRaises(CompletionFailure) as caught:
                    await self.invoke([b'{"error":{"message":"private-provider-text"}}'],
                                      status=status, headers={'content-type': 'application/json',
                                                               'x-request-id': 'req-error'})
                failure = caught.exception
                self.assertEqual(failure.error.code, f'http_{status}')
                self.assertEqual(failure.error.retryable, status in (429, 500, 502, 503, 504))
                self.assertFalse(failure.usage_known_zero)
                self.assertIsNone(failure.completion.input_tokens)
                self.assertEqual(failure.completion.provider_request_id, 'req-error')
                self.assertNotIn('private-provider-text', ''.join(traceback.format_exception(failure)))
                self.assertEqual(len(self.requests) - before, 1)
                self.assertTrue(self.clients[-1].is_closed())

    async def test_redirect_is_not_followed(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([], status=307, headers={'location': 'https://other.invalid'})
        self.assertEqual(caught.exception.error.code, 'http_307')
        self.assertEqual(len(self.requests), 1)

    async def test_transport_failure_before_headers_is_sanitized(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([], transport_error=httpx2.ConnectError('private-provider-text'))
        self.assertEqual(caught.exception.error.code, 'transport_error')
        self.assertFalse(caught.exception.usage_known_zero)
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.clients[0].is_closed())

    async def test_stream_read_error_is_sanitized_and_closed(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([chunk('{'), httpx2.ReadError('private-provider-text')])
        failure = caught.exception
        self.assertEqual(failure.error.code, 'transport_error')
        self.assertNotIn('private-provider-text', ''.join(traceback.format_exception(failure)))
        self.assertEqual(failure.completion.text, '{')
        self.assertIsNone(failure.completion.input_tokens)
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.body.closed)
        self.assertTrue(self.clients[0].is_closed())

    async def test_stream_read_timeout_is_sanitized(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([chunk('{'), httpx2.ReadTimeout('private-provider-text')])
        self.assertEqual(caught.exception.error.code, 'llm_timeout')
        self.assertTrue(self.body.closed)
        self.assertEqual(len(self.requests), 1)

    async def test_overall_timeout_applies_before_headers(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([], wait_before_headers=asyncio.Event(), timeout=.02)
        self.assertEqual(caught.exception.error.code, 'llm_timeout')
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.clients[0].is_closed())

    async def test_overall_timeout_applies_while_waiting_for_final_usage(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([chunk('{}', finish='stop'), asyncio.Event()], timeout=.02)
        self.assertEqual(caught.exception.error.code, 'llm_timeout')
        self.assertIsNone(caught.exception.completion.input_tokens)
        self.assertTrue(self.body.closed)
        self.assertTrue(self.clients[0].is_closed())
        self.assertEqual(len(self.requests), 1)

    async def test_cancel_during_stream_does_not_return_partial_result(self):
        task = asyncio.create_task(self.invoke([chunk('{'), asyncio.Event()]))
        # Yield once to let invoke create the fixture, then synchronize on its read.
        await asyncio.sleep(0)
        await asyncio.wait_for(self.body.blocked.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(task.cancelled())
        self.assertTrue(self.body.closed)
        self.assertTrue(self.clients[0].is_closed())
        self.assertEqual(len(self.requests), 1)

    async def test_cancel_before_headers_closes_client(self):
        task = asyncio.create_task(self.invoke([], wait_before_headers=asyncio.Event()))
        await asyncio.sleep(0)
        await asyncio.wait_for(self.request_started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.clients[0].is_closed())
        self.assertEqual(len(self.requests), 1)

    async def test_intermediate_usage_does_not_become_final_billing_after_interruption(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([chunk('{', usage={'prompt_tokens': 8, 'completion_tokens': 1}),
                               asyncio.Event()], timeout=.02)
        self.assertIsNone(caught.exception.completion.input_tokens)
        self.assertIsNone(caught.exception.completion.output_tokens)

    async def test_malformed_stream_and_error_event_do_not_escape_raw_errors(self):
        for value in (b'data: {broken-json\n\n', {'error': {'message': 'private-provider-text'}},
                      {'choices': 'invalid'}):
            with self.subTest(value=value):
                with self.assertRaises(CompletionFailure) as caught:
                    await self.invoke([value])
                self.assertEqual(caught.exception.error.code, 'invalid_provider_response')
                self.assertNotIn('private-provider-text', ''.join(traceback.format_exception(caught.exception)))
                self.assertTrue(self.body.closed)

    async def test_conflicting_finish_reasons_are_not_accepted(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([chunk('{}', finish='length'), chunk(finish='stop')])
        self.assertEqual(caught.exception.error.code, 'invalid_provider_response')

    async def test_content_after_finish_is_rejected(self):
        with self.assertRaises(CompletionFailure) as caught:
            await self.invoke([chunk('{}', finish='stop'), chunk('extra')])
        self.assertEqual(caught.exception.error.code, 'invalid_provider_response')

    async def test_invalid_input_never_reaches_sdk(self):
        defaults = {'messages': self.messages, 'max_tokens': 50, 'temperature': 0, 'timeout': 1}
        for changes in ({'messages': []}, {'messages': [{'role': 'user', 'content': 'x'}]},
                        {'max_tokens': True}, {'max_tokens': 0}, {'temperature': float('nan')},
                        {'timeout': 0}, {'timeout': float('inf')}):
            with self.subTest(changes=changes), \
                 patch('labestra.kt4.sdk_model.AsyncOpenAI') as factory:
                with self.assertRaises(CompletionFailure) as caught:
                    await self.model.complete(**(defaults | changes))
                self.assertTrue(caught.exception.usage_known_zero)
                self.assertEqual(caught.exception.error.code, 'invalid_input')
                factory.assert_not_called()


if __name__ == '__main__':
    unittest.main()
