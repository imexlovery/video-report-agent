"""Cancellable HTTP for Responses and its temporary Files, behind the sync writer."""

import asyncio
import json
import re
import socket
import threading
import time
from concurrent.futures import Future
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx

from ..failures import RequestDeadline
from .attempts import PROVIDER_CODES, InterruptedCall, checkpoint
from .config import RESPONSES, endpoint
from .original import request_summary

PROGRESS_INTERVAL = 5


class _NetworkLoop(asyncio.SelectorEventLoop):
    async def getaddrinfo(self, host, port, **options):
        # asyncio.run joins the default executor even after a timeout. A stalled
        # resolver must not delay cleanup. Only DNS runs here, never the HTTP call.
        result = Future()

        def resolve():
            if not result.set_running_or_notify_cancel():
                return
            try:
                result.set_result(socket.getaddrinfo(host, port, **options))
            except Exception as exc:
                result.set_exception(exc)

        threading.Thread(target=resolve, daemon=True).start()
        return await asyncio.wrap_future(result)


def run(exchange):
    return asyncio.run(exchange, loop_factory=_NetworkLoop)


@asynccontextmanager
async def bounded(timeout, phase, original):
    # A socket timeout resets on every read/write. Cancel the whole exchange
    # even while waiting for headers or a line that never ends.
    try:
        async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout) as client:
            yield client
    except (TimeoutError, httpx.TimeoutException) as exc:
        checkpoint(timeout_phase=phase)
        if original:
            raise RequestDeadline(phase) from exc
        raise InterruptedCall("响应流已超过总等待时间，费用未知") from exc


def headers_received(response, info):
    info.update(headers_at=time.time(), http_status=response.status_code)
    request_id = response.headers.get("x-request-id", "")
    if re.fullmatch(r"[a-zA-Z0-9_.:-]{1,160}", request_id):
        info["request_id"] = request_id
    checkpoint()


async def upload(url, headers, path, info, timeout):
    info.update(started_at=time.time(), total_bytes=path.stat().st_size, bytes_read=0)
    checkpoint()
    with path.open("rb") as movie:

        def progress():
            info.update(bytes_read=movie.tell(), progress_at=time.time())
            checkpoint()

        async def heartbeat():
            while True:
                await asyncio.sleep(PROGRESS_INTERVAL)
                progress()

        async with bounded(timeout, "upload", True) as client:
            task = asyncio.create_task(heartbeat())
            try:
                async with client.stream(
                    "POST",
                    url,
                    headers=headers,
                    files={"file": ("source.mp4", movie, "video/mp4")},
                    data={
                        "purpose": "user_data",
                        "expires_after[anchor]": "created_at",
                        "expires_after[seconds]": "3600",
                    },
                ) as response:
                    headers_received(response, info)
                    await response.aread()
                    response.raise_for_status()
                    return response.json()
            finally:
                task.cancel()
                progress()


async def delete(url, headers, timeout):
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout) as client:
        return await client.delete(url, headers=headers)


class ObservedStream(httpx.AsyncByteStream):
    def __init__(self, stream, info):
        self.stream = stream
        self.info = info

    async def __aiter__(self):
        async for chunk in self.stream:
            self.info["bytes_received"] += len(chunk)
            if chunk:
                self.info["last_byte_at"] = time.time()
            if chunk and "first_byte_at" not in self.info:
                self.info["first_byte_at"] = self.info["last_byte_at"]
                checkpoint()
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


async def _lines(response):
    # HTTPX aiter_lines strips delimiters, including on an unfinished final line.
    # Keep that distinction so bad complete JSON never authorizes a new request.
    pending = []
    async for chunk in response.aiter_text():
        *lines, tail = chunk.replace("\r", "\n").split("\n")
        for line in lines:
            pending.append(line)
            yield "".join(pending), True
            pending.clear()
        if tail:
            pending.append(tail)
    if pending:
        yield "".join(pending), False


def _has_refusal(item):
    content = item.get("content") if isinstance(item, dict) else None
    return isinstance(content, list) and any(
        isinstance(p, dict) and p.get("type") == "refusal" for p in content
    )


def _refusal(event):
    if event["type"] in ("response.refusal.delta", "response.refusal.done"):
        return True
    part, item = event.get("part"), event.get("item")
    if isinstance(part, dict) and part.get("type") == "refusal":
        return True
    return _has_refusal(item)


def response_failure(data):
    """Classify only allowlisted fields, even if the final receipt lacks a model."""
    details, error = data.get("incomplete_details"), data.get("error")
    reason = details.get("reason") if isinstance(details, dict) else None
    if reason == "content_filter" or any(
        _has_refusal(item) for item in data.get("output") or []
    ):
        return "output_content_rejected"
    if data.get("status") == "incomplete" and reason == "max_output_tokens":
        return reason
    code = error.get("code") if isinstance(error, dict) else None
    if error or data.get("status") == "failed":
        return code if code in PROVIDER_CODES else "unclassified"
    return None


def _video_event(info, event, size):
    """Bounded progress only. A partial stream never establishes usable evidence."""
    kind = info["last_event"]
    totals = info.setdefault("event_types", {})
    if kind not in totals and len(totals) >= 32:
        kind = "other"
    stats = totals.setdefault(kind, dict(count=0, json_bytes=0))
    stats["count"] += 1
    stats["json_bytes"] += size
    item = event.get("item")
    if kind != "response.output_item.done" or not isinstance(item, dict):
        return
    name = item.get("type")
    if name not in ("video_read_call", "video_read_call_output", "message", "reasoning"):
        name = "other"
    row = dict(type=name, at=info["last_event_at"], json_bytes=size)
    if name == "video_read_call":
        row.update(request_summary(item, time_limit=100000))
    elif name == "video_read_call_output" and isinstance(item.get("output"), dict):
        output = item["output"]
        row["has_audio"] = output.get("audio") is not None
        if isinstance(output.get("frames"), list):
            row["frame_count"] = len(output["frames"])
    items = info.setdefault("completed_items", [])
    if len(items) >= 32:
        items.pop(1)  # retain the first item and the most recent ones
    items.append(row)


def record_event(info, event, size, original):
    kind = event["type"]
    info["events_received"] += 1
    # A refusal or permanent failure takes precedence over any transient event.
    failure = None
    if _refusal(event):
        failure = "output_content_rejected"
    elif kind == "error":
        failure = response_failure({"error": event.get("error") or event})
    elif kind in ("response.completed", "response.incomplete", "response.failed"):
        failure = response_failure(event["response"])
    if failure and info.get("stream_failure") in (None, "server_error", "rate_limit_exceeded"):
        info["stream_failure"] = failure
    if "stream_failure" in info:
        info["provider_error"] = True
    info.update(
        last_event_at=time.time(),
        last_event=(
            kind
            if isinstance(kind, str) and re.fullmatch(r"[a-z0-9_.-]{1,96}", kind)
            else "unknown"
        ),
    )
    if original:
        _video_event(info, event, size)
    return kind


async def read_response(headers, payload, timeout, original):
    info = dict(
        started_at=time.time(),
        bytes_received=0,
        events_received=0,
        transport="http",
        client_request_id=uuid4().hex,
        phase="connect",
    )
    headers = {**headers, "X-Client-Request-Id": info["client_request_id"]}

    async def trace(name, details):
        # httpcore also emits events for the proxy CONNECT. Count only the POST.
        if name.endswith(".send_request_headers.started"):
            request = details["request"]
            if request.method == b"POST":
                info.update(
                    send_started_at=time.time(),
                    phase="sending",
                    request_bytes=int(dict(request.headers).get(b"Content-Length", 0)),
                )
        elif name.endswith(".send_request_body.complete") and "send_started_at" in info:
            info.update(sent_at=time.time(), phase="waiting_headers")
            checkpoint()

    checkpoint(response_stream=info)
    async with bounded(timeout, "responses", original) as client:
        async with client.stream(
            "POST", endpoint(RESPONSES), json=payload, headers=headers, extensions={"trace": trace}
        ) as result:
            info["phase"] = "receiving"
            headers_received(result, info)
            result.stream = ObservedStream(result.stream, info)
            if not result.is_success:
                # Keep the structured quota code available after the stream closes.
                await result.aread()
                result.raise_for_status()
            saved = 0
            async for line, terminated in _lines(result):
                if not line.startswith("data:"):
                    continue
                body = line[5:].lstrip()
                if not body.startswith("{"):
                    continue
                try:
                    event = json.loads(body)
                except json.JSONDecodeError:
                    if terminated or not original:
                        raise
                    raise InterruptedCall("响应流在事件中途结束，费用未知") from None
                kind = record_event(
                    info, event, len(body) if body.isascii() else len(body.encode()), original
                )
                if kind in ("response.completed", "response.incomplete", "response.failed"):
                    info["phase"] = "terminal"
                    return event["response"]
                if time.monotonic() - saved >= PROGRESS_INTERVAL:
                    checkpoint()
                    saved = time.monotonic()
            raise InterruptedCall("响应流未结束，费用未知")
