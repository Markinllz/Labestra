"""Async OpenAI-compatible streaming transport, with no implicit retries.

JSON mode preserves the KT3 wire format for both J1 and J2. The caller applies
parse_plan / parse_answer from response_schema after recording returned usage.
Native structured output remains subject to a provider-specific dev check.
"""

import asyncio
import math
import os
import time
from urllib.parse import urlsplit

from openai import (
    APIConnectionError, APIError, APIStatusError, APITimeoutError,
    AsyncOpenAI, AsyncStream, DefaultAsyncHttpxClient,
)
from pydantic import BaseModel, ConfigDict, Field

from labestra.llm import CompletionFailure

from .contracts import ModelReply


class _ProviderData(BaseModel):
    model_config = ConfigDict(strict=True, extra='ignore')


class _Usage(_ProviderData):
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)


class _Delta(_ProviderData):
    content: str | None = None


class _Choice(_ProviderData):
    index: int
    delta: _Delta
    finish_reason: str | None = None


class _Chunk(_ProviderData):
    choices: list[_Choice]
    usage: _Usage | None = None
    model: str | None = None
    system_fingerprint: str | None = None


class SDKModel:
    mode = 'live'

    def __init__(self, model_id: str, base_url: str):
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError('Set an explicit model_id')
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError('Set an explicit base_url')
        parsed = urlsplit(base_url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or
                parsed.password or parsed.query or parsed.fragment):
            raise ValueError('API base URL must be HTTPS without credentials/query/fragment')
        self.model_id = model_id
        self.base_url = base_url.rstrip('/')
        self.response_schema = None

    async def complete(self, messages: list[dict[str, str]], *, max_tokens: int,
                       temperature: float, timeout: float) -> ModelReply:
        """Consume one stream, including the final usage-only chunk.

        Cancellation propagates as CancelledError; local resources are closed.
        Closing a request does not guarantee provider-side cancellation/billing.
        ModelReply.model_version is the reported fingerprint when available,
        otherwise the reported model (possibly an alias), or 'unreported'.
        The requested model_id is never used as a substitute for provider data.
        """
        if (type(messages) is not list or not messages or
                any(type(m) is not dict or set(m) != {'role', 'text'} or
                    not isinstance(m['role'], str) or not m['role'].strip() or
                    not isinstance(m['text'], str) for m in messages) or
                type(max_tokens) is not int or max_tokens <= 0 or
                type(temperature) not in (int, float) or not math.isfinite(temperature) or
                not 0 <= temperature <= 1 or
                type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise CompletionFailure('invalid_input', usage_known_zero=True)
        key = os.environ.get('LABESTRA_API_KEY')
        if not key:
            raise CompletionFailure('credentials_missing', usage_known_zero=True)

        parts = []
        byte_count = 0
        input_tokens = output_tokens = None
        reported_model = fingerprint = None
        ttft = request_id = finish_reason = None

        def reply():
            return ModelReply(''.join(parts), input_tokens, output_tokens,
                              fingerprint or reported_model or 'unreported',
                              ttft, request_id, finish_reason)

        started = time.monotonic()
        try:
            # One client per call gives the invocation ownership of all sockets.
            # No redirects or hidden SDK retries; the Runtime owns retry policy.
            async with AsyncOpenAI(
                api_key=key, base_url=self.base_url, max_retries=0,
                http_client=DefaultAsyncHttpxClient(follow_redirects=False),
            ) as client:
                async with asyncio.timeout(timeout):
                    async with client.chat.completions.with_streaming_response.create(
                        model=self.model_id,
                        messages=[{'role': m['role'], 'content': m['text']} for m in messages],
                        max_tokens=max_tokens, temperature=temperature, timeout=timeout,
                        stream=True, stream_options={'include_usage': True},
                        response_format=({'type': 'json_schema', 'json_schema': {
                            'name': 'labestra_response', 'strict': True, 'schema': self.response_schema}}
                            if self.response_schema is not None else {'type': 'json_object'}),
                    ) as response:
                        request_id = response.headers.get('x-request-id') or None
                        # SDK decodes SSE/JSON. Parse dictionaries to avoid its
                        # permissive coercion of usage (e.g. True -> 1).
                        stream = await response.parse(to=AsyncStream[dict])
                        async for raw_chunk in stream:
                            chunk = _Chunk.model_validate(raw_chunk)
                            if chunk.model:
                                reported_model = chunk.model
                            if chunk.system_fingerprint:
                                fingerprint = chunk.system_fingerprint
                            for choice in chunk.choices:
                                if choice.index != 0:
                                    raise ValueError('unexpected_choice')
                                content = choice.delta.content
                                if content:
                                    if finish_reason is not None:
                                        raise ValueError('content_after_finish')
                                    if ttft is None:
                                        ttft = max(0., time.monotonic() - started)
                                    byte_count += len(content.encode('utf-8'))
                                    if byte_count > 2_000_000:
                                        raise CompletionFailure('response_too_large', completion=reply())
                                    parts.append(content)
                                if choice.finish_reason is not None:
                                    if (finish_reason is not None and
                                            finish_reason != choice.finish_reason):
                                        raise ValueError('conflicting_finish_reason')
                                    finish_reason = choice.finish_reason
                            if chunk.usage is not None and (finish_reason is not None or not chunk.choices):
                                # Usage-only chunks, or usage with/after finish,
                                # report the bill even for truncated output.
                                # Earlier content snapshots are incomplete.
                                input_tokens = chunk.usage.prompt_tokens
                                output_tokens = chunk.usage.completion_tokens
            result = reply()
            if finish_reason != 'stop':
                raise CompletionFailure('incomplete_completion', completion=result)
            if not result.text.strip():
                raise CompletionFailure('empty_completion', completion=result)
            return result
        except CompletionFailure:
            raise
        except APIStatusError as exc:
            request_id = exc.request_id or request_id
            raise CompletionFailure('http_' + str(exc.status_code),
                                    exc.status_code in {429, 500, 502, 503, 504},
                                    completion=reply()) from None
        except (APITimeoutError, TimeoutError):
            raise CompletionFailure('llm_timeout', True, completion=reply()) from None
        except APIConnectionError:
            raise CompletionFailure('transport_error', True, completion=reply()) from None
        except (APIError, ValueError, TypeError, AttributeError):
            # Provider errors can contain prompts/credentials. Expose a code only.
            raise CompletionFailure('invalid_provider_response', completion=reply()) from None
