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
FAILURE_CATEGORIES = frozenset({
    "video_protocol_error",
    "output_token_limit",
    "auth_or_quota_failure",
    "input_content_rejected",
    "output_content_rejected",
    "transient_provider_failure",
    "invalid_provider_request",
    "unknown_provider_failure",
    "execution_timeout",
    "input_rejected",
    "original_evidence_incomplete",
    "agent_error",
})


def _read_bounded_text(path, limit):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > limit:
        return None
    return path.read_text(encoding="utf-8", errors="ignore")


def recorded_failure_category(root):
    """Extract only an allowlisted failure category from sanitized local records."""
    try:
        text = _read_bounded_text(root / "failure-category", 64)
        if text is not None:
            value = text.strip()
            if value in FAILURE_CATEGORIES:
                return value
    except OSError:
        pass
    lines = []
    try:
        raw_log = _read_bounded_text(root / "model-attempts.jsonl", 8 * 1024 * 1024)
        if raw_log is not None:
            lines = raw_log.splitlines()
            for raw in reversed(lines):
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("kind") == "task_result":
                    if event.get("success") is True:
                        return None
                    cat = event.get("failure_category")
                    return cat if cat in FAILURE_CATEGORIES else None
    except OSError:
        pass
    next_dir = root / "next"
    try:
        if next_dir.is_dir() and not next_dir.is_symlink():
            raw_receipt = _read_bounded_text(next_dir / "receipt.json", 4 * 1024 * 1024)
            if raw_receipt is not None:
                data = json.loads(raw_receipt)
                if isinstance(data, dict):
                    if data.get("status") == "ok":
                        return None
                    calls = data.get("calls")
                    if isinstance(calls, list):
                        last_main = next(
                            (
                                call
                                for call in reversed(calls)
                                if isinstance(call, dict)
                                and call.get("name")
                                not in ("style", "diagram", "check", "term-search")
                            ),
                            None,
                        )
                        if last_main:
                            cat = last_main.get("failure_category")
                            return cat if cat in FAILURE_CATEGORIES else None
                        return None
    except (OSError, ValueError, TypeError):
        pass
    roles = {}
    last_main = None
    for raw in lines:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("kind") == "request_started":
            roles[event.get("attempt")] = event.get("agent_role")
        elif (
            event.get("kind") == "request_finished"
            and roles.get(event.get("attempt")) != "auxiliary"
        ):
            last_main = event
    if last_main and last_main.get("stop_reason") == "error":
        cat = last_main.get("failure_category")
        if cat in FAILURE_CATEGORIES:
            return cat
    return None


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
