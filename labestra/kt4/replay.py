"""Strict recorded-call playback. Owner: Sabukhi. Implementation pending."""

from pathlib import Path

from .contracts import RecordedCall


class ReplaySession:
    def __init__(self, path: Path):
        self.path = Path(path)

    def consume(self, *, kind: str, name: str, request: dict) -> RecordedCall:
        # Match order, kind, name and request; mismatch must fail, never use live API.
        raise NotImplementedError('KT4 workflow replay is not connected yet')

    def assert_exhausted(self) -> None:
        raise NotImplementedError('KT4 workflow replay is not connected yet')
