"""Shared integration types. No network calls or provider initialization."""

from dataclasses import dataclass
from typing import Literal, Protocol

from labestra.llm import Completion


@dataclass(frozen=True)
class ModelReply(Completion):
    # First nonempty content delta, measured from the start of the API call.
    # None means not measured (nonstreaming, no content, failed call).
    ttft_seconds: float | None = None
    provider_request_id: str | None = None
    finish_reason: str | None = None


class AsyncModel(Protocol):
    mode: str
    model_id: str

    async def complete(self, messages: list[dict[str, str]], *, max_tokens: int,
                       temperature: float, timeout: float) -> ModelReply: ...


@dataclass(frozen=True)
class RunMetadata:
    session_id: str
    run_id: str
    case_id: str
    variant: Literal['baseline', 'system']
    split: Literal['dev', 'visible', 'holdout']
    repeat_index: int
    mode: Literal['live', 'fixture', 'replay']


@dataclass(frozen=True)
class RecordedCall:
    sequence: int
    kind: Literal['model', 'tool', 'interaction']
    name: str
    request: dict
    response: object = None
    error: dict | None = None
