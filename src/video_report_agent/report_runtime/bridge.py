"""Adapt the native writer to the existing report workspace and usage schema."""

from pathlib import Path

import httpx

from ..report_content import fill_video_description
from ..usage import read_object
from . import Session, shared_material
from .codex import codex
from .config import selection
from .plugins import select, verify


class NativeFailure(RuntimeError):
    pass


def generate_report(run: Path, metadata: dict, video=None):
    chosen = selection(**metadata["model_selection"])
    options = metadata["next_runtime"]
    text = (run / "transcript.md").read_text()
    stages = []
    if options["terms"]:
        stages.append(select)
    if options["verify"]:
        if not video or options["public"]:
            raise ValueError("取证缺少受支持的视频")
        stages.append(verify)
    prefix = shared_material(text) if stages and options["max_calls"] > 1 else ""
    dest = run / "next"
    session = Session(
        dest,
        codex,
        chosen["model"],
        chosen["thinking"],
        max_calls=options["max_calls"],
        shared=prefix,
        brief=metadata["report_mode"] == "brief",
        trace_root=run,
    )
    try:
        session.run(text, video=video, plugins=stages, repair=True)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise NativeFailure(f"Next 生成失败（{type(exc).__name__}）") from None
    # The internal reader includes the complete transcript. Never export it to hosted reports.
    html = (dest / "report.html").read_text()
    if options["public"]:
        html = (
            html.split("<dialog ", 1)[0].replace('<button class="open">对照原文</button>', "")
            + "</body></html>"
        )
        if 'id="sources"' in html or "<script" in html:
            raise ValueError("未能移除原文数据")
    output = run / "report.html"
    output.write_text(html.replace("</h1>", "</h1>{{VIDEO_DESCRIPTION}}", 1))
    fill_video_description(output, run)
    return session


def calls(run):
    path = run / "next/receipt.json"
    if not path.is_file() or not read_object(run / "input.json").get("next_runtime"):
        return []
    data = read_object(path)
    results = []
    provider = (
        read_object(run / "input.json").get("model_selection", {}).get("provider", "openai-codex")
    )
    for item in data.get("calls", []):
        raw = item.get("usage") or {}
        details = raw.get("input_tokens_details", {})
        read = raw.get("cached_input_tokens", details.get("cached_tokens", 0))
        write = raw.get("cache_write_input_tokens", details.get("cache_write_tokens", 0))
        inputs = raw.get("input_tokens", 0)
        outputs = raw.get("output_tokens", 0)
        usage = dict(
            input=inputs - read - write,
            output=outputs,
            cacheRead=read,
            cacheWrite=write,
            totalTokens=inputs + outputs,
        )
        if item.get("cost"):
            usage["cost"] = {"total": float(item["cost"]["total_usd"])}
        results.append(
            dict(
                stage=item["name"],
                received_at=item.get("finished_at"),
                message=dict(
                    provider=provider,
                    model=item.get("model", data["model"]),
                    usage=usage,
                    stopReason="stop" if item["status"] == "ok" else "error",
                ),
            )
        )
    return results
