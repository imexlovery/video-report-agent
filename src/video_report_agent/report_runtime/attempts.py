"""Bounded request summaries for URL jobs. No prompts, credentials or error bodies."""

import json
import os
import subprocess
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


OUTPUT_LIMITS = ("max_output_tokens", "length", "MAX_TOKENS")
TRANSIENT = ("transport_error", "timeout", "server_error", "rate_limit_exceeded")
AUTH_CODES = ("insufficient_quota", "invalid_api_key", "billing_hard_limit_reached")
FILTER_CODES = ("content_filter", "data_inspection_failed", "content_policy_violation")
PROVIDER_CODES = (
    AUTH_CODES
    + FILTER_CODES
    + (
        "context_length_exceeded",
        "server_error",
        "rate_limit_exceeded",
    )
)


class SocketRejection(ValueError):
    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        self.status = status if type(status) is int and 400 <= status < 600 else None
        self.code = code if code in PROVIDER_CODES else None


def failure(exc, result, *, stream_failure=None):
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    reason = (result or {}).get("failure") or stream_failure
    if isinstance(exc, SocketRejection):
        status, reason = exc.status, exc.code
    code = reason if reason in PROVIDER_CODES else None
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            code = exc.response.json()["error"]["code"]
        except (ValueError, TypeError, KeyError, httpx.ResponseNotRead):
            code = None
    if code in AUTH_CODES:
        reason = "auth"
    elif code in FILTER_CODES:
        reason = "input_content_rejected"
    if isinstance(exc, RequestDeadline):
        category = "execution_timeout"
    elif reason in OUTPUT_LIMITS:
        category = "output_token_limit"
    elif reason == "video_protocol_error":
        category = reason
    elif status in (401, 402, 403) or reason == "auth":
        category = "auth_or_quota_failure"
    elif reason in ("input_content_rejected", "output_content_rejected"):
        category = reason
    elif stream_failure and reason not in TRANSIENT:
        category = (
            "invalid_provider_request" if reason == "context_length_exceeded"
            else "unknown_provider_failure"
        )
    elif (
        isinstance(exc, (httpx.TransportError, InterruptedCall))
        or status in (408, 409, 429)
        or (status and 500 <= status <= 599)
        or reason in TRANSIENT
    ):
        category = "transient_provider_failure"
    elif code == "context_length_exceeded" or (status and 400 <= status < 500):
        category = "invalid_provider_request"
    else:
        category = "unknown_provider_failure"
    # Never persist arbitrary provider strings, prompts or exception messages.
    detail = category
    if code in PROVIDER_CODES:
        detail = code
    elif reason in OUTPUT_LIMITS + TRANSIENT + ("incomplete_response", "malformed_event"):
        detail = reason
    elif isinstance(exc, httpx.RemoteProtocolError):
        detail = "remote_protocol_error"
    elif isinstance(exc, httpx.ReadError):
        detail = "read_error"
    elif isinstance(exc, httpx.ProxyError):
        detail = "proxy_error"
    elif isinstance(exc, httpx.ConnectTimeout):
        detail = "connect_timeout"
    elif isinstance(exc, httpx.ReadTimeout):
        detail = "read_timeout"
    elif isinstance(exc, httpx.TimeoutException):
        detail = "timeout"
    elif isinstance(exc, httpx.ConnectError):
        detail = "connection_error"
    elif isinstance(exc, InterruptedCall):
        timed_out = isinstance(
            exc.__cause__, (TimeoutError, httpx.TimeoutException, subprocess.TimeoutExpired)
        )
        detail = "timeout" if timed_out else "interrupted_stream"
    elif category == "unknown_provider_failure" and result:
        if result.get("status") == "incomplete":
            detail = "incomplete_response"
        elif result.get("status") == "completed" and not str(result.get("text") or "").strip():
            detail = "empty_response"
    return dict(failure_category=category, failure_reason=detail, http_status=status)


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
