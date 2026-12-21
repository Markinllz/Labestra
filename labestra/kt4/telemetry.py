"""Native Langfuse scopes and a local, redacted mirror of their observations."""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import os
import time

from langfuse import Langfuse, propagate_attributes

from .contracts import RunMetadata
from .replay import clean


def client_from_env():
    for name in ('LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY', 'LANGFUSE_BASE_URL'):
        if not os.environ.get(name):
            raise ValueError(f'{name} is required for live KT4 tracing')
    return Langfuse(base_url=os.environ['LANGFUSE_BASE_URL'],
                    public_key=os.environ['LANGFUSE_PUBLIC_KEY'],
                    secret_key=os.environ['LANGFUSE_SECRET_KEY'], sample_rate=1.)


class Observation:
    def __init__(self, native, row):
        self.native, self.row = native, row

    def update(self, **fields):
        safe = clean(fields)
        self.row.update({k: v.isoformat() if isinstance(v, datetime) else v for k, v in safe.items()})
        if self.native:
            self.native.update(**safe)


class Telemetry:
    def __init__(self, metadata: RunMetadata, *, client=None, experiment_id='dev'):
        if metadata.mode == 'live' and client is None:
            raise ValueError('Live runs require Langfuse; offline mirror is not a live trace')
        self.metadata, self.client = metadata, client
        self.experiment_id = experiment_id
        self.trace_id = Langfuse.create_trace_id(seed=metadata.run_id)
        self.observations, self.stack = [], []

    @contextmanager
    def span(self, name, inputs=None, *, kind='span', **fields):
        context = {'trace_id': self.trace_id} if not self.stack else None
        native_scope = (self.client.start_as_current_observation(
            name=name, as_type=kind, trace_context=context, input=clean(inputs), **fields)
            if self.client else nullcontext(None))
        meta = asdict(self.metadata)
        tags = [self.experiment_id, 'mode:' + meta['mode'], 'split:' + meta['split'],
                'variant:' + meta['variant']]
        attrs = (propagate_attributes(session_id=meta['session_id'], tags=tags,
                 metadata={**meta, 'experiment_id': self.experiment_id})
                 if self.client else nullcontext())
        start = time.monotonic()
        with attrs, native_scope as native:
            oid = native.id if native else hashlib.sha256(
                f'{self.trace_id}:{len(self.observations)}'.encode()).hexdigest()[:16]
            row = {'trace_id': self.trace_id, 'id': oid,
                   'parent_id': self.stack[-1] if self.stack else None,
                   'name': name, 'type': kind, 'input': clean(inputs),
                   'metadata': {**meta, 'experiment_id': self.experiment_id},
                   'started_at_utc': datetime.now(timezone.utc).isoformat()}
            self.observations.append(row)
            self.stack.append(oid)
            observation = Observation(native, row)
            try:
                yield observation
            except BaseException as exc:
                code = getattr(exc, 'reason', getattr(getattr(exc, 'error', None), 'code', type(exc).__name__))
                observation.update(level='ERROR', status_message=code)
                raise
            finally:
                row['duration_seconds'] = max(0., time.monotonic() - start)
                row['ended_at_utc'] = datetime.now(timezone.utc).isoformat()
                self.stack.pop()


def trace(metadata: RunMetadata, *, inputs: dict):
    return Telemetry(metadata, client=client_from_env()).span('request', inputs)
