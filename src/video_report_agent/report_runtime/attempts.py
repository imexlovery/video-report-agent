"""Bounded request summaries for URL jobs. No prompts, credentials or error bodies."""

import json
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar

import httpx

from ..failures import RequestDeadline

_observer = ContextVar("attempt_observer", default=None)


@contextmanager
def observe(session, record):
    token = _observer.set((session, record))
    try:
        yield
    finally:
        _observer.reset(token)


def checkpoint(**fields):
    observer = _observer.get()
    if observer:
        session, record = observer
        with session._io:
            record.update(fields)
            session.progress()


def time_left():
    return float(os.getenv("VIDEO_REPORT_RUN_DEADLINE", "inf")) - time.monotonic()


def request_timeout(limit, *, original=False):
    """Recheck after preparation/upload. Leave time to delete the file and render."""
    left = time_left()
    if left < (120 if original else 15):
        raise RequestDeadline()
    return min(limit, left - (45 if original else 10))


class InterruptedCall(ValueError):
    """A provider stream or subprocess ended before a terminal response."""


def failure(exc, result):
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    reason = (result or {}).get("failure")
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            code = exc.response.json()["error"]["code"]
        except (ValueError, TypeError, KeyError, httpx.ResponseNotRead):
            code = None
        if code in ("insufficient_quota", "invalid_api_key", "billing_hard_limit_reached"):
            reason = "auth"
        elif code in ("content_filter", "data_inspection_failed", "content_policy_violation"):
            reason = "input_content_rejected"
    if isinstance(exc, RequestDeadline):
        category = "execution_timeout"
    elif reason == "video_protocol_error":
        category = reason
    elif status in (401, 402, 403) or reason == "auth":
        category = "auth_or_quota_failure"
    elif reason in ("input_content_rejected", "output_content_rejected"):
        category = reason
    elif (
        isinstance(exc, (httpx.TransportError, InterruptedCall))
        or status in (408, 409, 429)
        or (status and 500 <= status <= 599)
        or reason in ("transport_error", "timeout")
    ):
        category = "transient_provider_failure"
    elif status and 400 <= status < 500:
        category = "invalid_provider_request"
    else:
        category = "unknown_provider_failure"
    return dict(failure_category=category, http_status=status)


def emit(session, kind, **fields):
    if not session.trace_root:
        return
    row = dict(runtime="next", kind=kind, timestamp=time.time(), **fields)
    with (session.trace_root / "model-attempts.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def interrupted_stream(exc, record):
    stream = record.get("response_stream")
    return (
        stream
        and isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError, InterruptedCall))
        and stream.get("http_status") in (None, 200)
        and not record.get("timeout_phase")
        and not stream.get("provider_error")
        and stream.get("last_event")
        not in ("response.completed", "response.incomplete", "response.failed")
    )


def can_resume_original(session, name, media, reserve):
    """Only replay an interrupted read of an already acknowledged file, once per job."""
    if not (
        session.hosted
        and session.original
        and session.trace_root
        and name.startswith("turn-")
        and media
        and media[0].get("type") == "original_mp4"
        and session.calls
    ):
        return False
    source = media[0]["source"]
    last = session.calls[-1]
    return (
        last["name"] == name
        and last.get("stream_interrupted")
        and source.file_id is not None
        and source.upload.get("cleanup") == "pending"
        and not any("retry_of" in call for call in session.calls)
        and session.max_calls - len(session.calls) > reserve
        and time_left() >= 120 * (1 + reserve)
        and not session.cancelled()
    )


def can_switch(session, category):
    if not (session.fallback or session.standby) or category != "transient_provider_failure":
        return False
    if len(session.calls) >= session.max_calls or not session.trace_root:
        return False
    if (session.trace_root / "cancel.requested").exists():
        return False
    return time_left() >= 120
