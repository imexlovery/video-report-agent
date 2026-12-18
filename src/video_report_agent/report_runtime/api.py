"""Stateless Responses, optionally with the server's native MP4 reader."""

import hmac
import json
import re
from time import monotonic

import httpx

from ..report_eval.direct import auth_headers
from ..video_formats import FILE_LIMIT
from .attempts import InterruptedCall, request_timeout, time_left
from .config import ASTRA
from .original import hosted_reads

FILES = "https://api.openai.com/v1/files"


def _proof(headers, file_id):
    # Never let an edited receipt authorize a DELETE on an unrelated account/file.
    return hmac.digest(
        headers["Authorization"].encode(), ("vreport-upload:" + file_id).encode(), "sha256"
    ).hex()


def _delete_upload(original, headers, file_id, timeout=30):
    timeout = min(timeout, time_left() - 10)
    if timeout <= 0:
        original.upload.update(cleanup="unconfirmed", pending_file_id=file_id)
        return
    try:
        response = httpx.delete(
            f"{FILES}/{file_id}", headers=headers, timeout=timeout, follow_redirects=False
        )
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
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    # Keep the model usage and a recoverable local identifier if deletion could not be verified.
    original.upload.update(cleanup="unconfirmed", pending_file_id=file_id)


def _reference(original, headers):
    if original.file_id is None:
        path = original.movie.path
        if path.stat().st_size > FILE_LIMIT:
            raise ValueError("完整 MP4 超过 Files 单文件限制")
        original.upload.update(cleanup="unknown", expires_after_seconds=3600)
        with path.open("rb") as movie:
            response = httpx.post(
                FILES,
                headers=headers,
                follow_redirects=False,
                timeout=request_timeout(240, original=True),
                files={"file": ("source.mp4", movie, "video/mp4")},
                data={
                    "purpose": "user_data",
                    "expires_after[anchor]": "created_at",
                    "expires_after[seconds]": "3600",
                },
            )
        response.raise_for_status()
        uploaded = response.json()
        file_id = uploaded.get("id")
        if not isinstance(file_id, str) or not re.fullmatch(r"file-[a-zA-Z0-9_-]{1,200}", file_id):
            raise ValueError("未返回有效的视频文件编号")
        original.cleanup.callback(original.remote.close)
        original.remote.callback(_delete_upload, original, headers, file_id)
        original.file_id = file_id
        original.upload.update(
            cleanup="pending", pending_file_id=file_id, proof=_proof(headers, file_id)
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
    from .config import RESPONSES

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
        headers = auth_headers(scope.get("OPENAI_API_KEY"))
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
        if original:
            if model != ASTRA or len(media) != 1 or not original.hosted or shared:
                raise ValueError("完整 MP4 需要独立的 Astra 视频会话")
            media = [_reference(original, headers)]
        payload = dict(
            model=model,
            store=False,
            max_output_tokens=limit,
            input=[dict(role="user", content=content_blocks(prompt, media, shared))],
        )
        if original:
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
        deadline = monotonic() + timeout
        with httpx.stream(
            "POST",
            "https://api.openai.com/v1/responses",
            json=payload,
            headers=headers,
            timeout=timeout,
        ) as result:
            try:
                result.raise_for_status()
            except httpx.HTTPStatusError:
                # Keep the structured quota code available after the stream closes.
                result.read()
                raise
            for line in result.iter_lines():
                if monotonic() >= deadline:
                    raise InterruptedCall("响应流已超过总等待时间，费用未知")
                if not line.startswith("data: {"):
                    continue
                event = json.loads(line[6:])
                if event["type"] in {
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                }:
                    data = event["response"]
                    break
            else:
                raise InterruptedCall("响应流未结束，费用未知")
        text = _answer(data.get("output") or [])
        response = dict(
            model=data["model"], usage=data.get("usage"), text=text, status=data["status"]
        )
        if (data.get("incomplete_details") or {}).get("reason") == "content_filter" or any(
            part.get("type") == "refusal"
            for msg in data.get("output") or []
            if msg.get("type") == "message"
            for part in msg.get("content") or []
        ):
            response["failure"] = "output_content_rejected"
        elif (data.get("error") or {}).get("code") in ("server_error", "rate_limit_exceeded"):
            response["failure"] = "transport_error"
        if original:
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
