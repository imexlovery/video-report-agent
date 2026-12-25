"""A task carries only its authorized model records, including on process boundaries."""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from .models import Profile, Route

_current = ContextVar("report_route", default=None)
JOB = "VREPORT_JOB_ROUTE"


@lru_cache(maxsize=1)
def _decode(raw):
    try:
        return Route.model_validate_json(raw)
    except ValueError:
        raise ValueError("任务模型配置无效") from None


def current():
    route = _current.get()
    if route is None and (raw := os.getenv(JOB)):
        return _decode(raw)
    return route


@contextmanager
def bind(route):
    if isinstance(route, Profile):
        route = Route(primary=route)
    token = _current.set(route.resolved() if any(v and v.api_key_env for k, v in route) else route)
    try:
        yield
    finally:
        _current.reset(token)


def reference():
    route = current()
    return route.reference() if route else None


def worker_env():
    route = current()
    return {JOB: route.model_dump_json()} if route else {}
