"""Gemini Developer API generateContent with inline parts, without the Files API."""

import base64
import json
import re
import subprocess
import tempfile
from pathlib import Path

import httpx

from .attempts import request_timeout
from .config import GEMINI, endpoint

MAX_INLINE = 18 * 1024 * 1024


def video_parts(video, windows):
    parts = []
    size = 0
    with tempfile.TemporaryDirectory() as root:
        for w in windows:
            duration = w["end"] - w["start"]
            rate = len(w["frames"]) / duration
            clip = Path(root) / "part.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-abort_on",
                    "empty_output",
                    "-xerror",
                    "-ss",
                    str(w["start"]),
                    "-i",
                    video.resolve(),
                    "-t",
                    str(duration),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0",
                    "-vf",
                    "fps=1,scale=-2:360",
                    "-c:v",
                    "libx264",
                    "-crf",
                    "30",
                    "-ac",
                    "1",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "40k",
                    "-movflags",
                    "+faststart",
                    clip,
                ],
                timeout=120,
                check=True,
                capture_output=True,
            )
            size += 4 * ((clip.stat().st_size + 2) // 3)
            if size > MAX_INLINE:
                raise ValueError("视频超过内联预算，请缩短片段")
            parts.extend(
                [
                    {"text": f"{w['id']} 原片 {w['start']:.2f} 到 {w['end']:.2f} 秒"},
                    {
                        "inlineData": {
                            "mimeType": "video/mp4",
                            "data": base64.b64encode(clip.read_bytes()).decode(),
                        },
                        "videoMetadata": {"fps": max(0.001, min(1, rate))},
                    },
                ]
            )
    return parts


def usage(raw, *, audio_requested=False):
    if not isinstance(raw, dict):
        return None
    n, c, out, t = (
        raw.get("promptTokenCount"),
        raw.get("cachedContentTokenCount", 0),
        raw.get("candidatesTokenCount"),
        raw.get("thoughtsTokenCount", 0),
    )
    if any(type(v) is not int or v < 0 for v in (n, c, out, t)) or c > n:
        return None
    result = dict(
        input_tokens=n, cached_input_tokens=c, output_tokens=out + t, reasoning_output_tokens=t
    )
    if raw.get("totalTokenCount", n + out + t) != n + out + t:
        result["inconsistent"] = True
    rows = raw.get("promptTokensDetails", [])
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or type(row.get("tokenCount")) is not int or row["tokenCount"] < 0
        for row in rows
    ):
        result["inconsistent"] = True
    elif audio_requested and not any(row.get("modality") == "AUDIO" for row in rows):
        result["inconsistent"] = True
    else:
        result["audio_tokens"] = sum(
            row["tokenCount"] for row in rows if row.get("modality") == "AUDIO"
        )
    return result


def gemini(key):
    def call(model, effort, prompt, media, limit):
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", model):
            raise ValueError("无效 Gemini 模型名")
        parts = [{"text": prompt}]
        for part in media:
            if part.get("type") == "input_image":
                typ, data = part["image_url"].split(";base64,")
                parts.append(dict(inlineData=dict(mimeType=typ.removeprefix("data:"), data=data)))
            elif part.get("type") == "input_text":
                parts.append({"text": part["text"]})
            else:
                parts.append(part)
        options = {"maxOutputTokens": limit}
        if effort != "default":
            options["thinkingConfig"] = {"thinkingLevel": effort.upper()}
        payload = dict(contents=[dict(role="user", parts=parts)], generationConfig=options)
        if len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_INLINE:
            raise ValueError("内容超过 Gemini 内联预算")
        res = httpx.post(
            endpoint(GEMINI) + "/" + model + ":generateContent",
            json=payload,
            headers={"x-goog-api-key": key},
            timeout=request_timeout(240),
            follow_redirects=False,
        )
        res.raise_for_status()
        data = res.json()
        candidates = data.get("candidates", [])
        row = candidates[0] if len(candidates) == 1 else {}
        answer = row.get("content", {}).get("parts", [])
        valid = row.get("finishReason") == "STOP" and all("text" in p for p in answer)
        return dict(
            model=data.get("modelVersion") or model,
            usage=usage(data.get("usageMetadata"), audio_requested=any(
                part.get("inlineData", {}).get("mimeType", "").startswith(("video/", "audio/"))
                for part in parts
            )),
            text="".join(p["text"] for p in answer if not p.get("thought")) if valid else "",
            status="completed" if valid else "failed",
            **(
                {"failure": "input_content_rejected"}
                if (data.get("promptFeedback") or {}).get("blockReason")
                else {"failure": "output_content_rejected"}
                if row.get("finishReason") == "SAFETY"
                else {"failure": "MAX_TOKENS"}
                if row.get("finishReason") == "MAX_TOKENS"
                else {}
            ),
        )

    call.windows = video_parts
    return call
