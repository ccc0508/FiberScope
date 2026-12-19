"""Record local stage timings for the Agent to export after tool completion."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter_ns, time_ns
from uuid import uuid4
from .observability import redact

_collector = ContextVar('stage_collector', default=None)
_parent = ContextVar('stage_parent', default=None)


class StageTrace:
    def __init__(self):
        self.records = []

    def __enter__(self):
        self.token = _collector.set(self)
        return self

    def __exit__(self, *args):
        _collector.reset(self.token)


def records():
    c = _collector.get()
    return list(c.records) if c else []


@contextmanager
def stage(name, **inputs):
    collector = _collector.get()
    if collector is None:
        yield {}
        return
    parent = _parent.get()
    record = dict(id=str(uuid4()), parent_id=parent,
                  name=name, status='started', started_at_ns=time_ns(), input=redact(inputs))
    collector.records.append(record)
    token = _parent.set(record['id'])
    started = perf_counter_ns()
    output = {}
    try:
        yield output
        record['status'] = 'completed'
    except BaseException as error:
        record.update(status='failed', error_type=type(error).__name__)
        raise
    finally:
        record.update(ended_at_ns=time_ns(), duration_ms=(perf_counter_ns()-started)/1e6,
                      output=redact(output))
        _parent.reset(token)
