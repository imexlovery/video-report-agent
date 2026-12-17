"""Per-job transport settings. Never change the process environment."""

import os
from contextlib import contextmanager
from contextvars import ContextVar

_current = ContextVar("report_route", default=({}, None))


@contextmanager
def bind(values, reference=None):
    token = _current.set((dict(values), reference))
    try:
        yield
    finally:
        _current.reset(token)


def reference():
    return _current.get()[1]


def get(name, default=None):
    values = _current.get()[0]
    return values.get(name, os.getenv(name, default))


def worker_env():
    """Pass only the current job's settings to its dedicated worker process."""
    values, ref = _current.get()
    return {**values, "VREPORT_ROUTE_REF": ref} if ref else {}
