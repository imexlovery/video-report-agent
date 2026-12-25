"""Public core command-line entry points."""

import argparse
import json
from contextlib import nullcontext
from pathlib import Path

from dotenv import load_dotenv

from .execution import generate
from .pi import PROJECT_ROOT
from .pipeline import create_run


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=Path, default=Path("runs"))
    parser.add_argument(
        "--database", type=Path, help="Shared embedding database; default runs/state.sqlite3"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("generate", "transcribe"):
        run = sub.add_parser(command)
        run.add_argument("url")
        if command == "generate":
            run.add_argument("--no-diagrams", action="store_true", help="关闭按需图示")
            run.add_argument("--runtime", choices=["pi", "next"],
                             help="覆盖 VREPORT_RUNTIME，未配置时沿用 Pi")
            run.add_argument("--provider")
            run.add_argument("--model", help="Next 模型")
            run.add_argument("--thinking", "--effort", dest="effort")
        login = run.add_mutually_exclusive_group()
        login.add_argument("--browser", help="仅需要登录时读取本机所选浏览器")
        login.add_argument("--cookies", type=Path, help="仅需要登录时读取本机 Cookie 文件")
        run.add_argument("--report-mode", choices=["standard", "brief"], default="standard")
        run.add_argument("--report-inspection", action="store_true",
                         help="Pi 检查初稿，Next 交付前检查手机和桌面布局")
        run.add_argument("--style-edit", action=argparse.BooleanOptionalAction, default=None,
                         help="独立文风校订（Pi 默认开启，Next agent 精读默认关闭）")
        run.add_argument("--term-correction", action="store_true", help="核对并修正名称与术语")
        run.add_argument(
            "--visual-enhancement", action="store_true", help="发送局部截图或带原声的视频片段"
        )
        run.add_argument("--transcript-mode", choices=["auto", "asr-only", "fused"], default="auto")
        run.add_argument("--ocr-mode", choices=["off", "auto", "roi", "on"], default="off")
        run.add_argument("--ocr-roi")
        run.add_argument("--subtitle-file", type=Path)
        run.add_argument("--asr-backend", choices=["mlx", "paraformer"])
        run.add_argument("--asr-model")
        run.add_argument("--ocr-backend", choices=["rapidocr"])
        run.add_argument(
            "--sources",
            nargs="+",
            choices=["asr", "subtitle_track", "bilibili_ai"],
            help="Selected sources in primary-source order; OCR is deferred",
        )
    compare = sub.add_parser("compare-asr")
    compare.add_argument("--manifest", type=Path, required=True)
    subtitles = sub.add_parser("audit-subtitles")
    subtitles.add_argument("--manifest", type=Path, required=True)
    subtitles.add_argument("--output", type=Path, required=True)
    for name in ("fetch-douyin", "fetch-xiaohongshu"):
        fetch = sub.add_parser(name, help="匿名优先取字幕，否则取音频；不运行 ASR 或报告")
        fetch.add_argument("url")
        login = fetch.add_mutually_exclusive_group()
        login.add_argument("--browser", help="仅平台明确要求登录时读取本机浏览器 Cookie，如 edge")
        login.add_argument("--cookies", type=Path, help="仅登录受限时读取本机导出的 Cookie 文件")
        fetch.add_argument("--output", type=Path, required=True)
    preflight = sub.add_parser("preflight", help="匿名检查四个平台的字幕或音频是否可访问")
    preflight.add_argument("url")
    material = sub.add_parser("fetch-source", help="统一取材入口，支持用户电脑上的登录回退")
    material.add_argument("url")
    material.add_argument("--output", type=Path, required=True)
    login = material.add_mutually_exclusive_group()
    login.add_argument("--browser")
    login.add_argument("--cookies", type=Path)
    nxt = sub.add_parser("next", help="用已有 Core 转写制作 Next 报告")
    nxt.add_argument("transcript", type=Path, help="带单元编号和时间的 transcript.md")
    nxt.add_argument("--output", required=True, type=Path, help="本次新建的输出目录")
    nxt.add_argument("--evidence", type=Path, help="可选的局部音画记录 JSON")
    action = nxt.add_mutually_exclusive_group(required=True)
    action.add_argument("--prepare", action="store_true", help="离线导出写作输入")
    action.add_argument("--import-html", type=Path, help="离线重排现有正文或 Standard 成稿")
    action.add_argument("--generate", action="store_true", help="生成新稿（默认 Pi）")
    args = parser.parse_args()
    if args.command != "next" or args.generate:
        load_dotenv(PROJECT_ROOT / ".env")
    if args.command == "next":
        if args.generate:
            from .report_runtime.config import runtime

            if runtime() == "next":
                if args.evidence:
                    parser.error("独立 Next 不导入外部旁证，请使用 --import-html 离线重排")
                from .report_runtime.__main__ import main as run_native

                run_native(
                    ["--transcript", str(args.transcript), "--output", str(args.output), "--repair"]
                )
                return 0
        from .next_report import run_next
        from .pi import PiError

        try:
            result = run_next(args.transcript, args.output, evidence=args.evidence,
                              import_html=args.import_html, generate=args.generate)
        except (OSError, ValueError, PiError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command in {"preflight", "fetch-source"}:
        from .audio import extract_audio
        from .ingest import UrlIngestError
        from .source_access import acquire_source, preflight_source

        try:
            if args.command == "preflight":
                result = preflight_source(args.url)
            else:
                source, snapshot, downloaded = acquire_source(
                    args.url, args.output, browser=args.browser, cookie_file=args.cookies,
                )
                material_root = args.output.resolve() / source.video_id
                result = {"platform": source.platform, "title": snapshot["title"],
                          "material_path": str(material_root / "source-material.json")}
                if downloaded:
                    audio = extract_audio(downloaded.media_path, material_root / "audio.wav")
                    result["audio_path"] = str(audio.path.resolve())
        except UrlIngestError as exc:
            print(json.dumps({"error": exc.category, "message": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("available", True) else 1
    if args.command in {"fetch-douyin", "fetch-xiaohongshu"}:
        from .douyin import fetch_douyin_media
        from .ingest import UrlIngestError
        from .xiaohongshu import fetch_xiaohongshu_media

        try:
            acquire = (fetch_douyin_media if args.command == "fetch-douyin"
                       else fetch_xiaohongshu_media)
            result = acquire(args.url, args.output, browser=args.browser, cookie_file=args.cookies)
        except UrlIngestError as exc:
            print(json.dumps({"error": exc.category, "message": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "audit-subtitles":
        from .compare_subtitles import audit_subtitles

        print(json.dumps(audit_subtitles(args.manifest, args.output), ensure_ascii=False, indent=2))
        return 0
    if args.command == "compare-asr":
        from .compare_asr import compare_asr

        output = compare_asr(args.manifest, args.runs)
        print(output)
        return 0 if json.loads((output / "status.json").read_text())["state"] == "COMPLETE" else 1
    if args.command in {"generate", "transcribe"}:
        active = nullcontext()
        extra = {}
        if args.command == "generate":
            from .report_runtime.config import runtime

            engine = args.runtime or runtime()
            if engine == "next":
                from .report_runtime import models, scope

                try:
                    row = models.named(args.model)
                    if args.provider and args.provider != row.provider:
                        parser.error("模型配置与指定协议不符")
                    chosen = row.selection(args.effort)
                except ValueError as exc:
                    parser.error(str(exc))
                active = scope.bind(row)
                extra = dict(
                    runtime_name="next",
                    next_style_edit=args.style_edit is True,
                    model_selection=chosen,
                )
            elif args.provider or args.model or args.effort:
                parser.error("--provider、--model 和 --thinking 仅适用于 Next")
        with active:
            status = generate(
                create_run(
                    args.runs,
                    args.url,
                    **extra,
                    diagrams=not getattr(args, "no_diagrams", False),
                    report_mode=args.report_mode,
                    term_correction=args.term_correction,
                    report_inspection=args.report_inspection,
                    style_edit=args.style_edit is not False,
                    visual_enhancement=args.visual_enhancement,
                    transcript_mode=args.transcript_mode,
                    transcript_sources=args.sources,
                    transcript_only=args.command == "transcribe",
                    ocr_mode=args.ocr_mode,
                    ocr_roi=args.ocr_roi,
                    subtitle_file=args.subtitle_file,
                    source_access=args.transcript_mode == "auto",
                    source_login=bool(args.browser or args.cookies),
                    asr_backend=args.asr_backend,
                    asr_model=args.asr_model,
                    ocr_backend=args.ocr_backend,
                    database_path=args.database,
                ),
                database_path=args.database,
                env={
                    **(scope.worker_env() if extra else {}),
                    "VIDEO_SOURCE_BROWSER": args.browser or "",
                    "VIDEO_SOURCE_COOKIE_FILE": str(args.cookies.resolve()) if args.cookies else "",
                },
            )
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0 if status["state"] in {"RENDERED", "TRANSCRIPT_READY"} else 1
