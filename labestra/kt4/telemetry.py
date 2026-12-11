"""Langfuse integration boundary. Owner: Sabukhi. Implementation pending."""

from contextlib import AbstractContextManager
from typing import Any

from .contracts import RunMetadata


def trace(metadata: RunMetadata, *, inputs: dict) -> AbstractContextManager[Any]:
    # Return a native Langfuse observation scope, not a second custom tracer.
    # Child observations use Langfuse SDK within this scope.
    raise NotImplementedError('KT4 Langfuse tracing is not connected yet')
