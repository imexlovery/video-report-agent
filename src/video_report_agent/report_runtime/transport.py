"""Cancellable HTTP for Responses and its temporary Files, behind the sync writer."""

import asyncio
import json
import re
import socket
import threading
import time
from concurrent.futures import Future
from contextlib import asynccontextmanager

import httpx

from ..failures import RequestDeadline
from .attempts import InterruptedCall, checkpoint

PROGRESS_INTERVAL = 5
RESPONSES_URL = "https://api.openai.com/v1/responses"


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
            if chunk and "first_byte_at" not in self.info:
                self.info["first_byte_at"] = time.time()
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


def _provider_error(event):
    if event["type"] in ("error", "response.refusal.delta", "response.refusal.done"):
        return True
    part, item = event.get("part"), event.get("item")
    if isinstance(part, dict) and part.get("type") == "refusal":
        return True
    content = item.get("content") if isinstance(item, dict) else None
    return isinstance(content, list) and any(
        isinstance(p, dict) and p.get("type") == "refusal" for p in content
    )


async def read_response(headers, payload, timeout, original):
    info = dict(started_at=time.time(), bytes_received=0, events_received=0)
    checkpoint(response_stream=info)
    async with bounded(timeout, "responses", original) as client:
        async with client.stream("POST", RESPONSES_URL, json=payload, headers=headers) as result:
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
                kind = event["type"]
                info["events_received"] += 1
                if _provider_error(event):
                    info["provider_error"] = True
                info.update(
                    last_event_at=time.time(),
                    last_event=(
                        kind
                        if isinstance(kind, str) and re.fullmatch(r"[a-z0-9_.-]{1,96}", kind)
                        else "unknown"
                    ),
                )
                if kind in ("response.completed", "response.incomplete", "response.failed"):
                    return event["response"]
                if time.monotonic() - saved >= PROGRESS_INTERVAL:
                    checkpoint()
                    saved = time.monotonic()
            raise InterruptedCall("响应流未结束，费用未知")
