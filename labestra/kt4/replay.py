"""Ordered request/response recordings. Replay never falls back to a live call."""

from dataclasses import asdict, is_dataclass
import json
import os
from pathlib import Path

from .contracts import RecordedCall


def clean(value):
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        secret = {'api_key', 'authorization', 'password', 'secret', 'access_token',
                  'langfuse_secret_key', 'langfuse_public_key'}
        return {k: '[REDACTED]' if k.lower() in secret else clean(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [clean(v) for v in value]
    if isinstance(value, str):
        for name in ('LABESTRA_API_KEY', 'LANGFUSE_SECRET_KEY', 'LANGFUSE_PUBLIC_KEY'):
            key = os.environ.get(name)
            if key:
                value = value.replace(key, '[REDACTED]')
    return value


class Recording:
    def __init__(self):
        self.calls = []

    def add(self, kind, name, request, response=None, error=None, *, duration=0.):
        call = clean(asdict(RecordedCall(len(self.calls), kind, name, request, response, error)))
        call['duration_seconds'] = max(0., duration)
        self.calls.append(call)

    def payload(self):
        return {'recording_version': 1, 'calls': self.calls}


class ReplaySession:
    def __init__(self, path: Path):
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        if data.get('recording_version') != 1 or not isinstance(data.get('calls'), list):
            raise ValueError('Unsupported recording')
        self.calls, self.position, self.seconds = data['calls'], 0, 0.

    def clock(self):
        return self.seconds

    def consume(self, *, kind: str, name: str, request: dict) -> RecordedCall:
        if self.position >= len(self.calls):
            raise ValueError('Replay exhausted; live fallback is forbidden')
        call = self.calls[self.position]
        if (call['sequence'] != self.position or call['kind'] != kind or
                call['name'] != name or call['request'] != clean(request)):
            raise ValueError('Replay request/order mismatch')
        self.position += 1
        duration = call['duration_seconds']
        if type(duration) not in (int, float) or not 0 <= duration < float('inf'):
            raise ValueError('Invalid recorded duration')
        self.seconds += duration
        return RecordedCall(**{k: call[k] for k in RecordedCall.__dataclass_fields__})

    def assert_exhausted(self) -> None:
        if self.position != len(self.calls):
            raise ValueError('Unused recorded calls')
