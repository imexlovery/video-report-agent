"""Stateless Responses, optionally with the server's native MP4 reader."""

import hmac
import json
import re
import time

import httpx

from ..report_eval.direct import auth_headers
from ..video_formats import FILE_LIMIT
from . import transport
from .attempts import PROVIDER_CODES, request_timeout, time_left
from .config import KEYS, RESPONSES, base_url, custom_endpoint, original_capable
from .original import hosted_reads


def files_url():
    return base_url(RESPONSES) + "/files"


def _proof(headers, file_id):
    # Never let an edited receipt authorize a DELETE on an unrelated account/file.
    prefix = files_url() + ":" if custom_endpoint(RESPONSES) else ""
    return hmac.digest(
        headers["Authorization"].encode(),
        (prefix + "vreport-upload:" + file_id).encode(),
        "sha256",
    ).hex()


def _delete_upload(original, headers, file_id, timeout=30):
    timeout = min(timeout, time_left() - 10)
    if timeout <= 0:
        original.upload.update(cleanup="unconfirmed", pending_file_id=file_id)
        return
    try:
        response = transport.run(transport.delete(f"{files_url()}/{file_id}", headers, timeout))
        if response.status_code == 404:
            original.upload.pop("pending_file_id", None)
            original.upload.pop("proof", None)
            original.upload["cleanup"] = "absent"
            return
        response.raise_for_status()
        result = response.json()
        if result.get("id") == file_id and result.get("deleted") is True:
            original.upload.pop("pending_file_id", None)
            original.upload.pop("proof", None)
            original.upload["cleanup"] = "deleted"
            return
    except (TimeoutError, httpx.HTTPError, ValueError, AttributeError):
        pass
    # Keep the model usage and a recoverable local identifier if deletion could not be verified.
    original.upload.update(cleanup="unconfirmed", pending_file_id=file_id)


def _reference(original, headers):
    if original.file_id is None:
        path = original.movie.path
        if path.stat().st_size > FILE_LIMIT:
            raise ValueError("完整 MP4 超过 Files 单文件限制")
        original.upload.update(cleanup="unknown", expires_after_seconds=3600)
        timeout = request_timeout(240, original=True)
        uploaded = transport.run(
            transport.upload(files_url(), headers, path, original.upload, timeout)
        )
        file_id = uploaded.get("id")
        if not isinstance(file_id, str) or not re.fullmatch(r"file-[a-zA-Z0-9_-]{1,200}", file_id):
            raise ValueError("未返回有效的视频文件编号")
        original.cleanup.callback(original.remote.close)
        original.remote.callback(_delete_upload, original, headers, file_id)
        original.file_id = file_id
        original.upload.update(
            cleanup="pending",
            pending_file_id=file_id,
            proof=_proof(headers, file_id),
            completed_at=time.time(),
        )
        if original.checkpoint:
            original.checkpoint()
        if uploaded.get("bytes") != path.stat().st_size:
            raise ValueError("上传回执与原片大小不符")
    return dict(type="input_video_reference", execution="server", file_id=original.file_id)


def finish_uploads(run, metadata):
    """Reap uploads if the author died after Files acknowledged receipt."""
    from types import SimpleNamespace

    from . import scope

    options = metadata.get("next_runtime") or {}
    path = run / "next/receipt.json"
    if (
        not options.get("original")
        or not path.is_file()
        or path.is_symlink()
        or (metadata.get("model_selection") or {}).get("provider") != RESPONSES
    ):
        return
    try:
        headers = auth_headers(scope.get(KEYS[RESPONSES]))
        data = json.loads(path.read_text())
        upload = data["playback"]["upload"]
        changed = False
        for entry in [upload, *(p["upload"] for p in upload.get("parts", []))]:
            file_id = entry.get("pending_file_id")
            if (
                entry.get("cleanup") not in ("pending", "unconfirmed")
                or not isinstance(file_id, str)
                or not re.fullmatch(r"file-[a-zA-Z0-9_-]{1,200}", file_id)
                or not hmac.compare_digest(entry.get("proof", ""), _proof(headers, file_id))
            ):
                continue
            _delete_upload(SimpleNamespace(upload=entry), headers, file_id, timeout=5)
            changed = True
        if changed:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
            tmp.replace(path)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # Keep the original record and the requested expiry when verification fails.
        return


def content_blocks(prompt, media, shared):
    """Only the immutable source view may be shared. Never cache appended observations."""
    if not shared or not prompt.startswith(shared):
        return [dict(type="input_text", text=prompt), *media]
    blocks = [dict(type="input_text", text=shared, prompt_cache_breakpoint={"mode": "explicit"})]
    if prompt[len(shared) :]:
        blocks.append(dict(type="input_text", text=prompt[len(shared) :]))
    return [*blocks, *media]


def _answer(output):
    """A progress message before a tool call is never part of the manuscript."""
    for message in reversed(output):
        if message.get("type") != "message" or message.get("role", "assistant") != "assistant":
            continue
        if message.get("phase") == "commentary":
            continue
        if message.get("status", "completed") != "completed":
            return ""
        parts = message.get("content") or []
        if any(p.get("type") == "refusal" for p in parts):
            return ""
        return "".join(p["text"] for p in parts if p.get("type") == "output_text")
    return ""


def responses(key, *, shared=""):
    headers = auth_headers(key)

    def request(model, effort, prompt, media, limit):
        original = media[0]["source"] if media and media[0].get("type") == "original_mp4" else None
        client = media[0].get("client_turn") if original else None
        if original:
            if original.client != bool(client):
                raise ValueError("原片执行模式不一致")
            if (
                not original_capable(RESPONSES, model)
                or len(media) != 1
                or not original.hosted
                or shared
            ):
                raise ValueError("完整 MP4 需要独立的原生视频会话")
            media = [] if client else [_reference(original, headers)]
        payload = dict(
            model=model,
            store=False,
            max_output_tokens=limit,
            input=[dict(role="user", content=content_blocks(prompt, media, shared))],
        )
        if client:
            client.configure(payload)
        elif original:
            payload["tools"] = [{"type": "video_read", "execution": "server"}]
            # This is the only available tool. Requiring a read does not guarantee
            # either channel, so the writer still checks the actual tool output.
            payload["tool_choice"] = "required"
        if effort != "default":
            payload["reasoning"] = {"effort": effort}
        if shared:
            payload["prompt_cache_options"] = {"mode": "explicit"}
        payload["stream"] = True
        timeout = request_timeout(900 if original else 240, original=bool(original))
        if client and client.socket:
            data = client.socket.request(headers, payload, timeout)
        else:
            data = transport.run(transport.read_response(headers, payload, timeout, bool(original)))
        text = _answer(data.get("output") or [])
        response = dict(
            model=data["model"], usage=data.get("usage"), text=text, status=data["status"]
        )
        incomplete = (data.get("incomplete_details") or {}).get("reason")
        code = (data.get("error") or {}).get("code")
        if incomplete == "content_filter" or any(
            part.get("type") == "refusal"
            for msg in data.get("output") or []
            if msg.get("type") == "message"
            for part in msg.get("content") or []
        ):
            response["failure"] = "output_content_rejected"
        elif data["status"] == "incomplete" and incomplete == "max_output_tokens":
            response["failure"] = "max_output_tokens"
        elif code in PROVIDER_CODES:
            response["failure"] = code
        if client:
            response["client_output"] = data.get("output") or []
        elif original:
            try:
                response["video_reads"] = hosted_reads(
                    data.get("output") or [], original.file_id, original.movie
                )
            except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                # A protocol failure must not swallow the paid response's usage.
                response.update(status="failed", video_reads=[])
                response.setdefault("failure", "video_protocol_error")
        return response

    return request
