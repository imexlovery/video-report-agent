"""Adapt the native writer to the existing report workspace and usage schema."""

import os
from pathlib import Path

import httpx

from ..failures import MissingOriginalEvidence, RequestDeadline
from ..report_content import _read_video_description
from ..usage import read_object
from . import build_session, scope
from .accounting import counts
from .config import profile
from .playback import InvalidMovie
from .plugins import select, verify


class NativeFailure(RuntimeError):
    def __init__(self, message, *, failure_category=None):
        super().__init__(message)
        self.failure_category = failure_category


def original_access(provider, execution=None):
    from .config import CODEX, RESPONSES

    if provider not in (CODEX, RESPONSES):
        raise ValueError("该接口不支持原片理解")
    from .config import video_execution

    if provider == RESPONSES:
        mode = video_execution() if execution is None else execution
        if mode not in ("server", "client"):
            raise ValueError("未知原片读取方式")
        return "upload" if mode == "server" else "playback"
    return "playback"


def require_original(chosen, options):
    from .config import RESPONSES, original_capable

    execution = options.get("video_execution", "server")
    if (
        execution not in ("client", "server")
        or options.get("video_transport", "http") not in ("websocket", "http")
        or (execution == "client" and chosen["provider"] != RESPONSES)
        or not original_capable(chosen["provider"], chosen["model"])
        or options.get("strategy") != "agent"
        or (
            options.get("public") is not False
            and (
                options.get("public") is not True
                or options.get("original_consent") != original_access(chosen["provider"], execution)
            )
        )
        or options.get("fallback")
        or options.get("standby")
        or options.get("terms")
        or options.get("screen_ocr")
        or options.get("verify")
        or options.get("indexed")
    ):
        raise ValueError("原片理解需要已授权的原生视频模型，不能同时使用转写或备用模型")


def validate_route(metadata):
    from .config import credential, media_capable, native_capable, selection

    try:
        chosen = metadata["model_selection"]
        options = metadata["next_runtime"]
        expected = scope.reference() or profile(chosen["provider"], chosen["model"]).reference()
        if options.get("route_ref") != expected:
            raise ValueError("缺少原任务的模型配置")
        if set(chosen) != {"provider", "model", "thinking"} or not all(chosen.values()):
            raise ValueError("缺少冻结的配置")
        selection(**chosen, defaults=False)
        if options.get("strategy", "workflow") not in ("agent", "workflow"):
            raise ValueError("未知 Next 策略")
        if options.get("public") and options.get("verify"):
            raise ValueError("公开任务不可取证")
        if options.get("verify"):
            pair = chosen["provider"], chosen["model"]
            if not media_capable(*pair) or options.get("native_media", True) != native_capable(
                *pair
            ):
                raise ValueError("取证能力变更")
        if options.get("term_search"):
            from .config import RESPONSES

            if (
                chosen["provider"] != RESPONSES
                or not options.get("terms")
                or options.get("original")
                or os.getenv("VREPORT_TERM_SEARCH") != "1"
            ):
                raise ValueError("原任务的查词授权已变更")
        if options.get("standby"):
            from .config import RESPONSES, standby_route

            if (
                not options.get("public")
                or chosen["provider"] != RESPONSES
                or options["standby"] != standby_route()
            ):
                raise ValueError("备用渠道配置已变化")
        if options.get("original"):
            require_original(chosen, options)
            if metadata.get("visual_enhancement") or metadata.get("transcript_sources"):
                raise ValueError("原片任务不可混用辅助输入")
        credential(chosen["provider"], chosen["model"])
    except (KeyError, ValueError, TypeError):
        raise NativeFailure("Next Provider 配置不可用或与提交时不同") from None


def generate_report(run: Path, metadata: dict, video=None):
    chosen = metadata["model_selection"]
    if scope.current() is None:
        try:
            row = profile(chosen["provider"], chosen["model"])
        except ValueError:
            raise NativeFailure("缺少任务模型配置") from None
        with scope.bind(row):
            return generate_report(run, metadata, video)
    options = metadata["next_runtime"]
    original = options.get("original") is True
    text = None if original else (run / "transcript.md").read_text()
    stages = []
    strategy = options.get("strategy", "workflow")
    if strategy == "workflow" and options["terms"]:
        stages.append(select)
    if options["verify"]:
        if not video or options["public"]:
            raise ValueError("取证缺少受支持的视频")
        if strategy == "workflow":
            stages.append(verify)
    dest = run / "next"
    try:
        validate_route(metadata)
        session = build_session(
            dest,
            chosen,
            transcript=text,
            description=_read_video_description(run) or "",
            native=original,
            client_video=original and options.get("video_execution") == "client",
            video_transport=options.get("video_transport", "http"),
            terms=options["terms"],
            verify=options["verify"],
            screen_ocr=options.get("screen_ocr") is True,
            max_calls=options["max_calls"],
            brief=metadata["report_mode"] == "brief",
            trace_root=run,
            strategy=strategy,
            style_edit=options.get("style_edit") is True,
            diagrams=options.get("diagrams") is True,
            indexed=options.get("indexed") is True,
        )
        if options["verify"] and options.get("native_media", True) != session.supports_native:
            raise ValueError("音画授权范围已变化")
        session.hosted = options["public"]
        session.term_search = options.get("term_search") is True
        session.standby = options.get("standby")
        stills = (
            original
            and metadata["report_mode"] == "standard"
            and (not session.hosted or options.get("stills") is True)
        )
        alternate = options.get("fallback")
        if alternate:
            from .config import selection

            if not session.hosted or alternate.get("provider") != chosen["provider"]:
                raise ValueError("备用模型必须与主模型共用渠道")
            session.fallback = selection(**alternate, defaults=False)
        article = session.run(
            text,
            video=video,
            plugins=stages,
            repair=True,
            check_layout=options.get("check_layout") is True,
            original=original,
            video_title=metadata.get("title") or "",
            stills=stills,
            attribution=" ".join(metadata.get("attribution", "").split()) if original else "",
        )
    except (MissingOriginalEvidence, RequestDeadline):
        raise
    except InvalidMovie as exc:
        from ..ingest import UrlIngestError

        raise UrlIngestError("ORIGINAL_VIDEO_INVALID", str(exc)) from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        from .attempts import recorded_failure_category

        category = recorded_failure_category(run)
        detail = f"，{category}" if category else ""
        raise NativeFailure(
            f"Next 生成失败（{type(exc).__name__}{detail}）",
            failure_category=category,
        ) from None
    html = (dest / "report.html").read_text()
    if options["public"]:
        if original:
            from ..next_report.light import render_light

            html = render_light(article, public=True, allow_stills=stills)
        elif article.standard:
            from ..next_report.standard import render_standard

            html = render_standard(article, public=True)
        else:
            html = html.partition("<script>")[0] + "</body></html>"
        if 'id="sources"' in html or "<script" in html:
            raise ValueError("未能移除原文数据")
    (run / "report.html").write_text(html)
    if metadata.get("report_inspection"):
        from .inspection import inspect

        inspect(run)
    return session


def calls(run):
    path = run / "next/receipt.json"
    if not path.is_file():
        return []
    metadata = read_object(run / "input.json")
    if not metadata.get("next_runtime"):
        return []
    data = read_object(path)
    results = []
    frozen = metadata.get("model_selection", {})
    provider = frozen.get("provider", "openai-codex")
    if not isinstance(data.get("calls"), list):
        return []
    for item in data["calls"]:
        if not isinstance(item, dict):
            continue
        model = item.get("model")
        if not isinstance(model, str) or not model.strip():
            model = frozen.get("model") or data.get("model")
        if not isinstance(model, str) or not model.strip():
            model = "unknown"
        usage = counts(item.get("usage"))
        if item.get("cost"):
            usage["cost"] = {"total": float(item["cost"]["total_usd"])}
            if item["cost"].get("source") in ("operator", "gateway"):
                usage["cost"]["source"] = item["cost"]["source"]
        results.append(
            dict(
                stage=item["name"],
                billing=item.get("billing", data.get("billing")),
                received_at=item.get("finished_at"),
                message=dict(
                    provider=item.get("provider") or provider,
                    model=model,
                    usage=usage,
                    stopReason="stop" if item["status"] == "ok" else "error",
                ),
            )
        )
    return results
