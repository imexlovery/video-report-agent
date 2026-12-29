"""Run Next with one selected provider."""

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from . import build_session, catalog, models, scope
from .config import (
    CODEX,
    PROVIDERS,
    RESPONSES,
    credential,
    describe,
    max_calls,
    media_capable,
    native_capable,
    next_strategy,
    original_capable,
    selection,
    video_execution,
    video_transport,
)
from .media import direct_video
from .plugins import select, verify


def _upload_cleanup(upload):
    if not upload.get("parts"):
        return upload.get("cleanup")
    states = [part["upload"].get("cleanup") for part in upload["parts"]]
    if all(state in ("deleted", "absent") for state in states):
        return "deleted" if "deleted" in states else "absent"
    return "unconfirmed"


def main(argv=None):
    load_dotenv(Path.cwd() / ".env")
    p = argparse.ArgumentParser(description=__doc__)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--refresh-catalog", action="store_true")
    src.add_argument("--list-models", action="store_true")
    src.add_argument("--discover", action="store_true")
    src.add_argument("--describe", action="store_true", help="离线查看模型能力和参考价")
    src.add_argument("--doctor", action="store_true")
    src.add_argument("--transcript", type=Path)
    src.add_argument("--native", type=Path, help="使用支持原生音视频的模型，跳过转写")
    src.add_argument("--mp4", type=Path, help="模型自主读原片，可上传视频或按需发送音画")
    p.add_argument(
        "--video-execution",
        choices=("server", "client"),
        help="Responses 原片执行位置，client 仅发送模型指定的音画",
    )
    p.add_argument("--attribution", default="", help="原片来源、作者、标题和链接，仅用于题头")
    p.add_argument("--stills", action="store_true", help="允许把作者选用的已读原片帧嵌入精读 HTML")
    p.add_argument(
        "--review-player", action="store_true", help="另存本地原片核对页，不嵌入视频文件"
    )
    p.add_argument("--image", type=Path, action="append", default=[])
    p.add_argument("--video", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--brief", action="store_true")
    p.add_argument(
        "--style-edit",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="独立校订 Next agent 精读文风，默认关闭",
    )
    p.add_argument("--no-diagrams", action="store_true", help="关闭 Next 精读按需绘图")
    p.add_argument("--description-file", type=Path, help="视频简介纯文本，仅用于报告排版")
    p.add_argument("--strategy", choices=("agent", "workflow"))
    p.add_argument("--provider", choices=PROVIDERS)
    p.add_argument("--model")
    p.add_argument("--thinking", "--effort", dest="effort")
    p.add_argument("--seconds-per-frame", type=int, default=40)
    p.add_argument("--sample-seconds", type=int)
    p.add_argument("--max-calls", type=int)
    p.add_argument(
        "--terms", action="store_true", help="允许查词，简写编号的 agent 精读还可随稿选点查证"
    )
    p.add_argument("--verify", action="store_true")
    p.add_argument("--screen-ocr", action="store_true", help="允许按原句本地抽帧识字，仅发送文字")
    p.add_argument("--repair", action="store_true")
    p.add_argument(
        "--check-layout",
        action=argparse.BooleanOptionalAction,
        help="精读出现连续长段时，在原预算内给作者一次局部调整机会。简写编号转写和 --mp4 默认开启",
    )
    p.add_argument("--keep-timecodes", action="store_true", help="向纯文字作者保留逐句起止秒数")
    a = p.parse_args(argv)
    try:
        if a.refresh_catalog:
            print(json.dumps(catalog.refresh()))
            return
        if a.list_models:
            print(
                json.dumps(
                    [
                        dict(alias=k, provider=r.provider, model=r.model, efforts=r.levels)
                        for k, r in models.read().items()
                        if not a.provider or a.provider == r.provider
                    ],
                    ensure_ascii=False,
                )
            )
            return
        row = models.named(a.model)
        if a.provider and a.provider != row.provider:
            p.error("模型配置与指定协议不符")
    except ValueError as exc:
        p.error(str(exc))
    with scope.bind(row):
        return execute(a, p, row)


def execute(a, p, row):
    provider = row.provider
    try:
        if a.discover:
            print(json.dumps(catalog.discover(provider), ensure_ascii=False))
            return
        config = selection(row.model, a.effort, provider=provider)
        profile = describe(**config) if a.describe or a.doctor else None
        direct = native_capable(provider, config["model"])
        if a.describe:
            print(
                json.dumps(
                    dict(profile, provider=provider, native_video=direct), ensure_ascii=False
                )
            )
            return
        strategy = next_strategy(a.strategy)
        credential(config["provider"])
        name = "codex-chatgpt" if provider == CODEX else "models.json"
        if a.max_calls is None:
            a.max_calls = max_calls()
        client_video = (
            a.mp4 is not None and provider == RESPONSES
            and (a.video_execution or video_execution()) == "client"
        )
        mode = video_transport() if client_video else None
    except ValueError as exc:
        p.error(str(exc))
    capable = media_capable(config["provider"], config["model"])
    billing = "subscription" if config["provider"] == CODEX else "api"
    if not 1 <= a.max_calls <= 6:
        p.error("请求上限须为 1 到 6")
    if a.doctor:
        import shutil

        print(
            json.dumps(
                dict(
                    **config,
                    credential_source=name,
                    strategy=strategy,
                    max_calls=a.max_calls,
                    media_capable=capable,
                    native_video=direct,
                    profile=profile,
                    billing=billing,
                    ffmpeg=bool(shutil.which("ffmpeg")),
                    ffprobe=bool(shutil.which("ffprobe")),
                    network_checked=False,
                )
            )
        )
        return
    if not a.output:
        p.error("需要 --output")
    if a.video_execution and (not a.mp4 or provider != RESPONSES):
        p.error("--video-execution 仅支持 Responses --mp4")
    if a.mp4:
        if (
            not original_capable(provider, config["model"])
            or strategy != "agent"
            or (a.brief and (a.stills or a.review_player))
            or a.sample_seconds is not None
            or a.seconds_per_frame != 40
        ):
            p.error("--mp4 需要支持原片的 agent 自主采样，速览不支持插帧和核对页")
        a.native = a.mp4
    elif a.attribution or a.stills or a.review_player:
        p.error("--attribution、--stills 和 --review-player 仅用于 --mp4")
    if a.native and (not direct or a.image or a.video or a.terms or a.verify):
        p.error("直读需要支持原生音视频的模型，不可同时使用附图或转写插件")
    if a.keep_timecodes and a.native:
        p.error("--keep-timecodes 只用于转写")
    if a.check_layout and (strategy != "agent" or a.brief):
        p.error("--check-layout 仅适用于 agent 精读")
    if a.screen_ocr:
        from .media import ocr_available

        if (
            not a.video
            or not a.transcript
            or a.verify
            or a.image
            or strategy != "agent"
            or not ocr_available()
        ):
            p.error(
                "--screen-ocr 需要 agent、--transcript、--video 和 enhancement 依赖，不能发送音画"
            )
    if a.verify and (not a.video or not capable):
        p.error("局部核查需要图像或音视频能力和 --video")
    if strategy == "workflow" and a.verify and not a.terms:
        p.error("workflow 局部核查需要 --terms")
    if not a.native and (a.sample_seconds is not None or a.seconds_per_frame != 40):
        p.error("采样参数仅供直读使用")
    if a.description_file and strategy != "agent":
        p.error("--description-file 仅用于 Next agent")
    stages = []
    if a.native and strategy == "workflow":
        stages.append(direct_video(a.seconds_per_frame, a.sample_seconds))
    if strategy == "workflow" and a.terms:
        stages.append(select)
    if strategy == "workflow" and a.verify:
        stages.append(verify)
    text = a.transcript.read_text() if a.transcript else None
    engine = build_session(
        a.output,
        config,
        transcript=text,
        terms=a.terms,
        verify=a.verify,
        screen_ocr=a.screen_ocr,
        native=bool(a.native),
        client_video=client_video,
        video_transport=mode,
        max_calls=a.max_calls,
        brief=a.brief,
        diagrams=not a.no_diagrams,
        style_edit=a.style_edit,
        indexed=bool(
            a.transcript
            and strategy == "agent"
            and not (a.keep_timecodes or a.verify or a.brief or a.image)
        ),
        description=a.description_file.read_text(encoding="utf-8") if a.description_file else "",
        strategy=strategy,
    )
    engine.run(
        text,
        video=a.video or a.native,
        images=a.image,
        plugins=stages,
        repair=a.repair,
        seconds_per_frame=a.seconds_per_frame,
        sample_seconds=a.sample_seconds,
        original=bool(a.mp4),
        attribution=a.attribution,
        stills=a.stills,
        check_layout=a.check_layout,
        review_player=a.review_player,
    )
    extra = {}
    if engine.original:
        summary = engine.original.summary()
        if a.review_player:
            extra["review_player"] = str(a.output.resolve() / "review.html")
        extra.update(
            reader=summary["reader"],
            media_reads=len(summary["reads"]),
            distinct_frames=summary["distinct_frames"],
            audio_seconds=summary["audio_seconds"],
            upload_cleanup=_upload_cleanup(summary.get("upload", {})),
        )
        if any("api_equivalent_range" in c for c in engine.calls):
            extra["api_equivalent_usd_is_upper_estimate"] = True
    print(
        json.dumps(
            dict(
                report=str(a.output.resolve() / "report.html"),
                calls=len(engine.calls),
                strategy=strategy,
                **config,
                billing=billing,
                estimated_usd=sum(float(c["cost"]["total_usd"]) for c in engine.calls)
                if all("cost" in c for c in engine.calls)
                else None,
                api_equivalent_usd=sum(
                    float(c["api_equivalent"]["total_usd"]) for c in engine.calls
                )
                if all("api_equivalent" in c for c in engine.calls)
                else None,
                **extra,
            )
        )
    )


if __name__ == "__main__":
    main()
