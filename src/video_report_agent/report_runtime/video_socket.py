"""One Responses WebSocket per writer turn, including local decoding intervals."""

import asyncio
import json
import os
import threading
import time
from contextlib import suppress
from urllib.parse import urlsplit
from urllib.request import proxy_bypass
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.protocol import State

from ..failures import RequestDeadline
from . import transport
from .attempts import InterruptedCall, SocketRejection, checkpoint
from .config import RESPONSES, endpoint


def socket_url():
    return endpoint(RESPONSES).replace("https://", "wss://", 1).replace("http://", "ws://", 1)


PING_INTERVAL = 15


class _Connect(connect):
    def process_redirect(self, exc):
        # Never forward an authenticated upgrade to another endpoint.
        return exc


def _proxy():
    if proxy_bypass(urlsplit(socket_url()).hostname):
        return None
    return (
        os.getenv("https_proxy")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("all_proxy")
        or os.getenv("ALL_PROXY")
        or True
    )


class ResponseSocket:
    def __init__(self):
        self.loop = transport._NetworkLoop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.ws = None
        self.previous = None
        self.cursor = 0
        self.connection_id = None

    async def _disconnect(self):
        ws, self.ws = self.ws, None
        self.previous = None
        self.cursor = 0
        if ws is not None:
            with suppress(OSError, WebSocketException, TimeoutError):
                await ws.close()

    def close(self):
        try:
            asyncio.run_coroutine_threadsafe(self._disconnect(), self.loop).result()
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
            self.loop.close()

    def request(self, headers, payload, timeout):
        # Keep the event loop alive for control frames during blocking FFmpeg work.
        return asyncio.run_coroutine_threadsafe(
            self._request(headers, payload, timeout), self.loop
        ).result()

    async def _request(self, headers, payload, timeout):
        info = dict(
            started_at=time.time(),
            transport="websocket",
            phase="connect",
            bytes_received=0,
            events_received=0,
        )
        checkpoint(response_stream=info)
        try:
            async with asyncio.timeout(timeout):
                return await self._exchange(headers, payload, info)
        except TimeoutError as exc:
            checkpoint(timeout_phase="responses")
            raise RequestDeadline("responses") from exc
        except InvalidStatus as exc:
            info["http_status"] = exc.response.status_code
            raise SocketRejection("原片 WebSocket 握手未通过", exc.response.status_code) from None
        except ConnectionClosed as exc:
            info["close_code"] = exc.rcvd.code if exc.rcvd else None
            info["sent_close_code"] = exc.sent.code if exc.sent else None
            if exc.sent and exc.sent.code == 1011 and exc.sent.reason == "keepalive ping timeout":
                info["ping_timeout"] = True
                checkpoint(timeout_phase="responses")
                raise RequestDeadline("responses") from None
            if {info["close_code"], info["sent_close_code"]} & {1002, 1003, 1007, 1008, 1009}:
                raise ValueError("原片 WebSocket 拒绝请求") from None
            raise InterruptedCall("原片连接中断，费用未知") from None
        except (WebSocketException, OSError) as exc:
            info["transport_error"] = type(exc).__name__
            raise ValueError("原片 WebSocket 连接失败") from None
        finally:
            if info["phase"] != "terminal":
                await self._disconnect()

    async def _exchange(self, headers, payload, info):
        if self.ws is None or self.ws.state is not State.OPEN:
            await self._disconnect()
            self.connection_id = uuid4().hex
            info["client_request_id"] = self.connection_id
            self.ws = await _Connect(
                socket_url(),
                additional_headers={**headers, "X-Client-Request-Id": self.connection_id},
                proxy=_proxy(),
                compression=None,
                max_size=16 * 1024 * 1024,
                open_timeout=20,
                close_timeout=2,
                ping_interval=PING_INTERVAL,
                ping_timeout=30,
            )
        info.update(
            client_request_id=self.connection_id,
            connected_at=time.time(),
            incremental=bool(self.previous),
        )
        message = dict(payload, type="response.create")
        message.pop("stream", None)
        if self.previous:
            message.update(
                previous_response_id=self.previous, input=payload["input"][self.cursor :]
            )
        body = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        info.update(phase="sending", request_bytes=len(body.encode()), send_started_at=time.time())
        checkpoint()
        await self.ws.send(body)
        info.update(phase="waiting_event", sent_at=time.time())
        checkpoint()
        saved = time.monotonic()
        while True:
            raw = await self.ws.recv(decode=False)
            info["bytes_received"] += len(raw)
            info["last_byte_at"] = time.time()
            info.setdefault("first_byte_at", info["last_byte_at"])
            info["phase"] = "receiving"
            if self.ws.latency:
                info["ping_rtt_ms"] = round(self.ws.latency * 1000, 1)
            event = json.loads(raw)
            if event.get("type") == "error":
                code = (event.get("error") or {}).get("code")
                if (self.previous and code == "previous_response_not_found") or (
                    code == "websocket_connection_limit_reached"
                ):
                    info["context_lost"] = True
                    raise InterruptedCall("原片连接上下文已失效")
                info["provider_error"] = True
                status = event.get("status")
                error = SocketRejection("原片 WebSocket 返回服务错误", status, code)
                info["http_status"] = error.status
                raise error
            kind = transport.record_event(info, event, len(raw), True)
            if kind in ("response.completed", "response.incomplete", "response.failed"):
                data = event["response"]
                self.previous = data.get("id")
                # accept() appends the entire output, then the new local tool results.
                self.cursor = len(payload["input"]) + len(data.get("output") or [])
                info["phase"] = "terminal"
                return data
            if time.monotonic() - saved >= transport.PROGRESS_INTERVAL:
                checkpoint()
                saved = time.monotonic()
