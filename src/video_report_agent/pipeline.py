"""One sequential URL → ASR → Pi → report pipeline."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import traceback
import uuid
from pathlib import Path

from yt_dlp.cookies import YoutubeDLCookieJar

from .asr import AsrError, transcribe_audio
from .audio import AudioExtractionError, extract_audio
from .bilibili_preview import mark_report
from .bilibili_subtitles import SubtitleError, fetch_subtitles, validate_sources
from .diagram import diagram_model_config
from .failures import MissingOriginalEvidence, RequestDeadline, UnintelligibleContent, asr_failure
from .ingest import (
    BilibiliSource,
    UrlIngestError,
    YouTubeSource,
    download_bilibili_video,
    download_original_video,
    download_youtube_audio,
    subtitle_snapshot_name,
)
from .media_config import is_mlx_model, resolve_media_config
from .paraformer import CloudAsrError
from .pi import PI_AGENT_DIR, PiError, PiRunner, initialize_pi_config
from .report_image import render_report_image
from .report_runtime import DRAFT_DOCUMENTS
from .report_runtime.bridge import NativeFailure, validate_route
from .retention import cleanup_media
from .reuse import (
    acquire_cache,
    cache_key,
    reuse_asr,
    reuse_download,
    reuse_transcript,
    transcript_documents,
    valid_asr_payload,
    validated_transcript,
)
from .run_files import write_json
from .source_access import (
    download_preview,
    download_source_audio,
    prepare_source,
    prepare_source_result,
    resolve_source,
)
from .storage import CacheProductionFailed, Store
from .style_edit import STYLE_DOCUMENTS, edit_report, recover_interrupted_style
from .term_correction import search_config
from .trace import RunTrace
from .transcript import build_transcript
from .transcript_foundation import parse_roi
from .visual import (
    VISUAL_DOCUMENTS,
    describe_frames,
    fetch_evidence_video,
    fetch_video,
    require_aligned_tracks,
    sample_frames,
)
from .youtube_subtitles import fetch_youtube_subtitles

SOURCE_FIELDS = ("title", "description", "uploader", "attribution", "duration_ms", "preview")


def create_run(
    root: Path,
    url: str,
    *,
    report_mode="standard",
    diagrams=True,
    diagram_model_selection=None,
    term_correction: bool = False,
    report_inspection: bool = False,
    style_edit: bool = True,
    next_style_edit: bool = False,
    original_video: bool = False,
    original_consent=None,
    search_provider=None,
    search_model=None,
    visual_enhancement: bool = False,
    screen_ocr: bool = False,
    transcript_mode="asr-only",
    transcript_sources=None,
    transcript_only=False,
    ocr_mode="off",
    ocr_roi=None,
    subtitle_file=None,
    model_selection=None,
    model_recovery=None,
    next_fallback=None,
    next_standby=None,
    asr_backend=None,
    asr_model=None,
    ocr_backend=None,
    database_path=None,
    db=None,
    export=True,
    subtitle_content=None,
    subtitle_name=None,
    source_access=False,
    source_login=False,
    prepared_source=None,
    evidence_mode=None,
    runtime_name="pi",
    hosted=False,
) -> Path:
    if original_video and (
        runtime_name != "next" or (hosted and not original_consent)
        or transcript_only or transcript_mode != "auto"
        or transcript_sources is not None or subtitle_file or subtitle_content is not None
        or ocr_mode != "off" or visual_enhancement or term_correction or source_login
    ):
        raise ValueError("原片理解需要 Next 和原片授权，不能同时使用转写或辅助取证")
    if report_mode not in ("standard", "brief"):
        raise ValueError("report_mode must be standard or brief")
    if transcript_mode not in {"auto", "asr-only", "fused"}:
        raise ValueError("transcript_mode must be auto, asr-only or fused")
    if ocr_mode == "on":
        ocr_mode = "roi"
    if ocr_mode not in {"off", "auto", "roi"}:
        raise ValueError("ocr_mode must be off, auto or roi")
    if transcript_mode == "fused" and ocr_mode == "roi":
        parse_roi(ocr_roi)
    if transcript_sources is not None:
        validate_sources(transcript_sources)
        if ocr_mode != "off":
            raise ValueError("自选文字稿来源暂不启用 OCR")
        if (
            subtitle_file or subtitle_content is not None
        ) and "subtitle_track" not in transcript_sources:
            raise ValueError("导入字幕时请选择字幕轨来源")
        transcript_mode = "selected"
    if transcript_mode == "auto" and (
        ocr_mode != "off" or subtitle_file or subtitle_content is not None
    ):
        raise ValueError("自动路由不接受 OCR 或导入字幕，请使用手动选源")
    if source_login and transcript_mode != "auto":
        raise ValueError("--browser / --cookies 登录取材仅支持自动选源。")
    source = resolve_source(url)
    if prepared_source is not None and (
        prepared_source.get("version") != 1
        or prepared_source.get("video_id") != source.video_id
        or not isinstance(prepared_source.get("snapshot"), dict)
    ):
        raise ValueError("预检查素材与视频不匹配。")
    youtube = isinstance(source, YouTubeSource)
    external = not isinstance(source, BilibiliSource)
    if screen_ocr and (
        external or runtime_name != "next" or original_video
        or transcript_only or visual_enhancement
    ):
        raise ValueError("屏幕文字核对仅支持 Next 的 B 站转写任务，不能同时发送画面")
    if external and (transcript_mode != "auto" or visual_enhancement):
        raise ValueError("此平台仅支持自动选源，暂不支持画面增强。")
    if transcript_mode == "auto" and asr_backend is None:
        asr_model = asr_model or os.getenv("ASR_MODEL") or None
        asr_backend = "mlx" if asr_model and is_mlx_model(asr_model) else "paraformer"
    media_config = (
        resolve_media_config(
            asr_backend,
            asr_model,
            ocr_backend,
            require_credentials=transcript_mode != "auto",
        )
        if not original_video and (transcript_sources is None or "asr" in transcript_sources)
        else {}
    )
    native = {}
    if runtime_name not in ("pi", "next"):
        raise ValueError("未知生成运行时")
    if runtime_name == "next" and not transcript_only:
        from .report_runtime.config import credential, media_capable, selection, settings

        if model_recovery:
            raise ValueError("Next 不使用 Pi 的回退")
        spec = model_selection or {}
        if not isinstance(spec, dict) or set(spec) - {"provider", "model", "thinking"}:
            raise ValueError("Next 只接受模型和档位")
        model_selection = selection(**spec)
        if visual_enhancement and not media_capable(
            model_selection["provider"], model_selection["model"]
        ):
            raise ValueError("局部核查需要图像或音视频能力")
        if db is None:
            credential(model_selection["provider"],model_selection["model"])
        native["next_runtime"] = settings(
            terms=term_correction,
            verify=visual_enhancement,
            public=hosted,
            provider=model_selection["provider"],
            model=model_selection["model"], fallback=next_fallback,
        )
        if (term_correction and model_selection["provider"] == "openai-responses"
                and native["next_runtime"]["strategy"] == "agent"
                and os.getenv("VREPORT_TERM_SEARCH") == "1"):
            native["next_runtime"]["term_search"] = True
        if screen_ocr:
            from .report_runtime.media import ocr_available

            if native["next_runtime"]["strategy"] != "agent" or not ocr_available():
                raise ValueError("屏幕文字核对需要 Next agent 和本地 OCR 依赖")
            native["next_runtime"]["screen_ocr"] = True
        if next_fallback:
            if not hosted or next_fallback.get("provider") != model_selection["provider"]:
                raise ValueError("备用模型必须与主模型共用渠道")
            native["next_runtime"]["fallback"]=selection(**next_fallback, defaults=False)
        if next_standby:
            from .report_runtime.config import RESPONSES, standby_route

            if (
                not hosted or model_selection["provider"] != RESPONSES
                or original_video or visual_enhancement or next_standby != standby_route()
            ):
                raise ValueError("不允许此文本备用渠道")
            native["next_runtime"]["standby"] = next_standby
        if original_video:
            from .report_runtime.bridge import require_original
            from .report_runtime.config import RESPONSES, video_execution, video_transport

            if model_selection["provider"] == RESPONSES:
                native["next_runtime"]["video_execution"] = video_execution()
                if native["next_runtime"]["video_execution"] == "client":
                    native["next_runtime"]["video_transport"] = video_transport()

            if hosted:
                native["next_runtime"]["original_consent"] = original_consent
            require_original(model_selection, native["next_runtime"])
            native["next_runtime"]["original"] = True
            if hosted and report_mode == "standard":
                native["next_runtime"]["stills"] = True
        if visual_enhancement:
            from .report_runtime.config import native_capable

            audio = native_capable(model_selection["provider"], model_selection["model"])
            if evidence_mode is not None and evidence_mode != (
                "audio_video" if audio else "images"
            ):
                raise ValueError("核查方式与模型能力不一致，请重新选择")
            native["next_runtime"]["native_media"] = audio
        # The top-level diagrams flag is for Pi. Next never inherits Pi drawing credentials.
        native["next_runtime"]["diagrams"] = bool(
            diagrams and not original_video and report_mode == "standard"
            and native["next_runtime"]["strategy"] == "agent"
        )
        native["next_runtime"]["indexed"] = bool(
            report_mode == "standard" and native["next_runtime"]["strategy"] == "agent"
            and not visual_enhancement and not original_video
        )
        native["next_runtime"]["check_layout"] = native["next_runtime"]["indexed"] or (
            original_video and report_mode == "standard"
        )
        if next_style_edit:
            if report_mode != "standard" or native["next_runtime"]["strategy"] != "agent":
                raise ValueError("Next 独立文风校订仅适用于 agent 精读")
            native["next_runtime"]["style_edit"] = True
        diagrams = style_edit = False
    diagrams = diagrams and not transcript_only and report_mode != "brief"
    drawing = diagram_model_config(diagram_model_selection) if diagrams else None
    run = root.resolve() / uuid.uuid4().hex
    content = Path(subtitle_file).read_text() if subtitle_file else subtitle_content
    metadata = {
        **native,
        **(search_config(search_provider, search_model) if term_correction and not native else {}),
        **({"model_selection": model_selection} if model_selection else {}),
        **({"model_recovery": model_recovery} if model_recovery else {}),
        **({"diagram_model_selection": drawing} if drawing else {}),
        **media_config,
        "url": source.canonical_url,
        "video_id": source.video_id,
        "report_mode": report_mode,
        "diagrams": diagrams,
        "term_correction": term_correction,
        "report_inspection": report_inspection,
        "style_edit": style_edit,
        "visual_enhancement": visual_enhancement,
        "transcript_mode": transcript_mode,
        **({"source_access": True} if source_access or (external and not youtube) else {}),
        **({"source_login": True} if source_login else {}),
        **({"transcript_sources": transcript_sources} if transcript_sources is not None else {}),
        **({"transcript_only": True} if transcript_only else {}),
        "ocr_mode": ocr_mode,
        "ocr_roi": ocr_roi,
        "subtitle_file": (
            "subtitle" + Path(subtitle_file or subtitle_name).suffix
            if content is not None else None
        ),
    }
    status = {
        "run_id": run.name,
        "state": "QUEUED",
        "stage": "QUEUED",
        "started_at": time.time(),
        **(
            {"model_name": model_recovery.get("selected", {}).get("name")} if model_recovery else {}
        ),
    }
    if prepared_source is not None:
        snapshot = prepared_source["snapshot"]
        metadata.update({key: snapshot[key] for key in SOURCE_FIELDS if key in snapshot})
    store = Store(database_path or root / "state.sqlite3", initialize=db is None)
    with store.transaction(db) as connection:
        if db is None:
            store.mark_writes_open(db=connection)
        store.register(run, metadata, status, db=connection)
        if prepared_source is not None:
            store.document(run.name, "source-preparation.json",
                           json.dumps(prepared_source, ensure_ascii=False), db=connection)
        if content is not None:
            store.document(run.name, metadata["subtitle_file"], content, db=connection)
    if export:
        if db is not None:
            raise ValueError("Export must happen after the caller transaction commits")
        store.export(run.name)
    return run


def generate(
    run: Path, *, database_path=None, execution_id=None, render_image: bool = True,
) -> dict:
    store = Store(database_path or run.parent / "state.sqlite3", initialize=False)
    standalone = execution_id is None
    if standalone:
        execution_id = store.claim_run(run.name)
        store.supervise(run.name, execution_id)
    store.worker(run.name, execution_id, os.getpid())
    store.export(run.name, include_report=False)
    record = store.run(run.name)
    metadata = record["input"]
    status = record["status"]
    status.update(video_id=metadata["video_id"])

    def update(stage: str, **fields):
        if stage in {"RENDERED", "TRANSCRIPT_READY", "FAILED"}:
            fields["finished_at"] = time.time()
        status.update(state=stage, stage=stage, **fields)
        if stage not in {"RENDERED", "TRANSCRIPT_READY", "FAILED"}:
            store.stage(run.name, execution_id, status)
        write_json(run / "status.json", status)

    trace = RunTrace(run)

    def load_prepared(documents):
        prepared = json.loads(documents["source-preparation.json"]) if (
            documents.get("source-preparation.json")
        ) else None
        if prepared and prepared.get("download_info"):
            store.document(run.name, "source-preparation.json", json.dumps(
                {k: v for k, v in prepared.items() if k != "download_info"}, ensure_ascii=False,
            ))
        return prepared

    def prepare_transcript():
        documents = store.documents(run.name)
        prepared = load_prepared(documents)
        automatic = metadata.get("transcript_mode") == "auto"
        selected = metadata.get("transcript_sources")
        needs_asr = selected is None or "asr" in selected
        asr_failed = False

        def continue_without_asr(exc):
            nonlocal needs_asr, asr_failed
            if (
                not selected
                or not metadata.get("duration_ms")
                or not (
                    metadata.get("subtitle_file")
                    or any(
                        source.get("status") == "READY"
                        for source in status.get("transcript_source_status", {}).values()
                    )
                )
            ):
                return False
            needs_asr, asr_failed = False, True
            status.setdefault("transcript_source_status", {})["asr"] = {
                "status": "FAILED",
                "count": 0,
                "error_code": type(exc).__name__,
            }
            return True

        source = resolve_source(metadata["url"])
        youtube = isinstance(source, YouTubeSource)
        auto_tracks = (["subtitle_track", "bilibili_ai"] if isinstance(source, BilibiliSource)
                       else ["subtitle_track"])
        source_cookies = None
        if automatic or (selected and (not needs_asr or any(s != "asr" for s in selected))):
            update("TRANSCRIBING")
            requested = (
                auto_tracks
                if automatic
                else [
                    s
                    for s in selected
                    if s != "asr" and not (s == "subtitle_track" and metadata.get("subtitle_file"))
                ]
            )
            with trace.span("subtitles", input={"sources": requested}) as detail:
                try:
                    if automatic and prepared and prepared.get("snapshot"):
                        subtitle_snapshot = prepared["snapshot"]
                        source_cookies = YoutubeDLCookieJar()
                    elif automatic and metadata.get("source_access"):
                        _, subtitle_snapshot, source_cookies = prepare_source(
                            metadata["url"], browser=os.getenv("VIDEO_SOURCE_BROWSER") or None,
                            cookie_file=os.getenv("VIDEO_SOURCE_COOKIE_FILE") or None,
                            allow_login=metadata.get("source_login", False),
                        )
                    elif youtube:
                        subtitle_snapshot = fetch_youtube_subtitles(source)
                    else:
                        subtitle_snapshot = (
                            fetch_subtitles(source, requested, first_available=True)
                            if automatic
                            else fetch_subtitles(source, requested)
                        )
                except SubtitleError as exc:
                    if not needs_asr:
                        raise
                    subtitle_snapshot = {
                        "sources": {
                            s: {
                                "status": "LOGIN_REQUIRED"
                                if exc.category == "SUBTITLE_LOGIN_REQUIRED"
                                else "FAILED",
                                "count": 0,
                            }
                            for s in requested
                        }
                    }
                else:
                    if (
                        automatic
                        and isinstance(source, BilibiliSource)
                        and source_cookies is not None
                        and not subtitle_snapshot.get("preview")
                        and (
                            os.getenv("BILIBILI_SESSDATA", "").strip()
                            or os.getenv("BILIBILI_SUBTITLE_BROWSER", "").strip()
                        )
                        and not any(
                            track["status"] == "READY"
                            for track in subtitle_snapshot["sources"].values()
                        )
                    ):
                        # Public material is already accessible. Use the service login
                        # only for subtitles, keeping the original media access path.
                        try:
                            supplement = fetch_subtitles(
                                source, requested, first_available=True,
                            )
                            # A login retry may have better captions but poorer metadata.
                            if not (supplement.get("description") or "").strip():
                                supplement["description"] = (
                                    subtitle_snapshot.get("description")
                                    or metadata.get("description") or ""
                                )
                            subtitle_snapshot = supplement
                        except SubtitleError as exc:
                            detail["authenticated_retry_error"] = exc.category
                name = subtitle_snapshot_name(metadata["video_id"])
                write_json(run / name, subtitle_snapshot)
                documents[name] = json.dumps(subtitle_snapshot)
                store.document(run.name, name, documents[name])
                metadata.update(
                    {
                        key: subtitle_snapshot[key]
                        for key in SOURCE_FIELDS if key in subtitle_snapshot
                    }
                )
                status["transcript_source_status"] = {
                    key: {k: v for k, v in value.items() if k != "body"}
                    for key, value in subtitle_snapshot["sources"].items()
                }
                detail.update(output=status["transcript_source_status"])
        if automatic:
            chosen = next(
                (
                    kind
                    for kind in auto_tracks
                    if subtitle_snapshot["sources"].get(kind, {}).get("status") == "READY"
                ),
                "asr",
            )
            selected = [chosen]
            needs_asr = chosen == "asr"
            metadata["resolved_transcript_sources"] = selected
            if needs_asr:
                # Credentials are only required once the subtitle route really reaches ASR.
                resolve_media_config(
                    metadata["asr_backend"],
                    metadata["asr_model"],
                    metadata["ocr_backend"],
                )
        snapshot = store.cache("download", cache_key("download", metadata))
        if snapshot and snapshot["state"] == "READY":
            documents.update(json.loads(snapshot["payload_json"]).get("documents", {}))
        transcript_key = cache_key("transcript", metadata, documents)
        if metadata.get("transcript_mode") == "fused" and not (
            snapshot and snapshot["state"] == "READY"
        ):
            transcript_claim = "DEFER"
        else:
            try:
                transcript_claim, _ = acquire_cache(
                    store, "transcript", transcript_key, run, execution_id
                )
            except CacheProductionFailed as exc:
                # A waiter has its own captions and can finish without the producer's ASR.
                # Cancellation, deadlines and unrelated cache errors must still propagate.
                if str(exc) != "Selected ASR source failed" or not continue_without_asr(exc):
                    raise
                transcript_claim = "UNCLAIMED"
        transcript_source = (
            reuse_transcript(run, metadata, database_path=store.path, key=transcript_key)
            if transcript_claim == "READY"
            else None
        )
        status["download_reused_from"] = None
        try:
            if transcript_source is None and needs_asr:
                update("DOWNLOADING")
                with trace.span("download", input={"video_id": metadata["video_id"]}) as detail:
                    request_subtitles = metadata.get("transcript_mode") == "fused"
                    audio_only = (
                        bool(selected) or metadata.get("transcript_mode", "asr-only") == "asr-only"
                    )
                    download_key = cache_key("download", metadata)
                    download_claim, cache = acquire_cache(
                        store,
                        "download",
                        download_key,
                        run,
                        execution_id,
                    )
                    while True:
                        downloaded, download_source = reuse_download(
                            source,
                            run,
                            request_subtitles=request_subtitles,
                            audio_only=audio_only,
                            preview=metadata.get("preview"),
                            database_path=store.path,
                        )
                        if downloaded is not None:
                            break
                        if download_claim == "PRODUCE":
                            downloaded = (
                                download_source_audio(source, run, metadata, source_cookies,
                                                      prepared=prepared)
                                if source_cookies is not None else
                                download_youtube_audio(source, run, metadata) if youtube
                                else download_bilibili_video(
                                    source, run, request_subtitles=request_subtitles,
                                    audio_only=audio_only,
                                )
                            )
                            break
                        store.invalidate_media(
                            "download", download_key, cache["producer_run"], cache["execution_id"]
                        )
                        download_claim, cache = acquire_cache(
                            store, "download", download_key, run, execution_id
                        )
                    store.artifact(
                        run.name,
                        "download/" + downloaded.media_path.name,
                        downloaded.media_path,
                        "media",
                    )
                    for path in (run / "download").glob("source.*"):
                        if path.suffix in {".json", ".srt", ".vtt", ".ass"}:
                            store.document(run.name, "download/" + path.name, path.read_text())
                    if download_claim == "PRODUCE":
                        store.ready_cache(
                            "download",
                            download_key,
                            run.name,
                            execution_id,
                            {
                                "media": str(downloaded.media_path),
                                "documents": {
                                    name: body
                                    for name, body in store.documents(run.name).items()
                                    if name.startswith("download/")
                                },
                            },
                        )
                    else:
                        store.use_cache(run.name, "download", download_key, download_source)
                    detail.update(
                        output={"media": downloaded.media_path.name},
                        reused_from=download_source,
                    )
                status["download_reused_from"] = download_source
                metadata.update(
                    download_audio_only=(
                        store.run(download_source)["input"].get("download_audio_only", False)
                        if download_source else audio_only
                    ),
                    title=downloaded.title,
                    uploader=downloaded.uploader,
                    attribution=downloaded.attribution,
                )
                if metadata.get("transcript_mode") == "fused":
                    actual_key = cache_key("transcript", metadata, store.documents(run.name))
                    if transcript_claim == "DEFER" or actual_key != transcript_key:
                        if transcript_claim == "PRODUCE":
                            store.release_cache(
                                "transcript",
                                transcript_key,
                                run.name,
                                execution_id,
                                "Downloaded subtitle snapshot changed",
                            )
                        transcript_key = actual_key
                        transcript_claim, _ = acquire_cache(
                            store, "transcript", transcript_key, run, execution_id
                        )
                        if transcript_claim == "READY":
                            transcript_source = reuse_transcript(
                                run, metadata, database_path=store.path, key=transcript_key
                            )
        except (UrlIngestError, AudioExtractionError, AsrError, CloudAsrError) as exc:
            if not continue_without_asr(exc):
                raise
        write_json(run / "input.json", metadata)
        store.metadata(run.name, metadata, execution_id=execution_id)
        status["title"] = metadata.get("title")
        status["transcript_reused_from"] = transcript_source
        if transcript_source is None:
            update("TRANSCRIBING")
            try:
                if needs_asr:
                    with trace.span(
                        "ffmpeg", input={"media": downloaded.media_path.name}
                    ) as detail:
                        audio = extract_audio(downloaded.media_path, run / "audio.wav")
                        store.artifact(run.name, "audio.wav", run / "audio.wav", "media")
                        detail.update(
                            output={
                                "audio": audio.path.name,
                                "duration_ms": audio.probe.duration_ms,
                            }
                        )
                    with trace.span(
                        "asr",
                        backend=metadata["asr_backend"],
                        model=metadata["asr_model"],
                        input={"audio": audio.path.name},
                    ) as detail:
                        asr_key = cache_key("asr", metadata)
                        asr_source = None
                        while asr_source is None:
                            claim, _ = acquire_cache(store, "asr", asr_key, run, execution_id)
                            if claim == "PRODUCE":
                                break
                            asr_source = reuse_asr(run, metadata, database_path=store.path)
                        status["asr_reused_from"] = asr_source
                        if asr_source is None:
                            status["asr_performed"] = True
                            asr = transcribe_audio(
                                audio.path,
                                model=metadata["asr_model"],
                                backend=metadata["asr_backend"],
                                base_url=metadata["asr_base_url"],
                                language=metadata["asr_language"],
                                parameters=metadata["asr_parameters"],
                                task_path=run / "asr-task.json",
                            )
                            write_json(run / "asr.json", asr.to_dict())
                            if not valid_asr_payload(asr.to_dict()):
                                raise AsrError("ASR produced no valid ordered segments")
                            store.capture(run, execution_id, names=("asr.json", "asr-task.json"))
                            store.ready_cache(
                                "asr", asr_key, run.name, execution_id, {"asr": asr.to_dict()}
                            )
                            segments = len(asr.segments)
                        else:
                            segments = len(json.loads((run / "asr.json").read_text())["segments"])
                        detail.update(
                            output={"artifact": "asr.json", "segments": segments},
                            reused_from=asr_source,
                        )
            except (AudioExtractionError, AsrError, CloudAsrError) as exc:
                if not continue_without_asr(exc):
                    raise
            with trace.span("transcript") as detail:
                options = argparse.Namespace(
                    transcript_mode=metadata.get("transcript_mode", "asr-only"),
                    transcript_sources=selected,
                    asr_failed=asr_failed,
                    ocr_mode=metadata.get("ocr_mode", "off"),
                    ocr_roi=metadata.get("ocr_roi"),
                    ocr_backend=metadata.get("ocr_backend", "rapidocr"),
                    subtitle_file=(
                        run / metadata["subtitle_file"] if metadata.get("subtitle_file") else None
                    ),
                )
                build, _, _ = build_transcript(
                    options,
                    source_path=downloaded.media_path if needs_asr else None,
                    artifact_root=run,
                    asr_path=run / "asr.json",
                    source_duration_ms=audio.probe.duration_ms
                    if needs_asr
                    else metadata["duration_ms"],
                    manifest=metadata,
                )
                transcript = [f"# {metadata['title']}", metadata["attribution"], ""]
                if selected:
                    status["transcript_primary_source"] = build.manifest.primary_source
                    status["transcript_source_status"] = build.manifest.source_status
                    status.setdefault(
                        "asr_performed", needs_asr and not bool(status.get("asr_reused_from"))
                    )
                    transcript += [f"文字稿主来源：{build.manifest.primary_source}", ""]
                transcript.extend(
                    f"[{u.unit_id} | {u.start_ms / 1000:.3f}–{u.end_ms / 1000:.3f}s] "
                    f"{u.canonical_text}"
                    for u in build.canonical_units
                )
                (run / "transcript.md").write_text("\n".join(transcript))
                if validated_transcript(run, metadata) is None:
                    raise ValueError("Transcript is incomplete or incompatible")
                documents = store.capture(run, execution_id)
                if asr_failed:
                    if transcript_claim == "PRODUCE":
                        store.release_cache(
                            "transcript",
                            transcript_key,
                            run.name,
                            execution_id,
                            "Selected ASR source failed",
                        )
                else:
                    store.ready_cache(
                        "transcript",
                        transcript_key,
                        run.name,
                        execution_id,
                        {"documents": transcript_documents(documents), "metadata": metadata},
                    )
                detail.update(
                    output={
                        "artifact": "transcript.md",
                        "units": len(build.canonical_units),
                    }
                )
        else:
            with trace.span("transcript") as detail:
                detail.update(reused_from=transcript_source, output={"artifact": "transcript.md"})
            if selected:
                manifest = json.loads((run / "transcript-manifest.json").read_text())
                status["transcript_primary_source"] = manifest.get("primary_source")
                status["transcript_source_status"] = manifest["source_status"]
                status["asr_performed"] = False
        return source

    try:
        native = metadata.get("next_runtime") or {}
        if native:
            validate_route(metadata)
        video = None
        if native.get("original"):
            source = resolve_source(metadata["url"])
            update("DOWNLOADING")
            with trace.span("download", input={"video_id": metadata["video_id"]}) as detail:
                prepared = load_prepared(store.documents(run.name))
                if (not prepared and metadata.get("source_access")
                        and isinstance(source, BilibiliSource)):
                    # Local original-video submissions have no hosted quote.
                    checked = prepare_source_result(source.canonical_url, original=True)
                    prepared = checked["material"]
                    if prepared and prepared["snapshot"].get("preview"):
                        snapshot = prepared["snapshot"]
                        metadata.update({k: snapshot[k] for k in SOURCE_FIELDS if k in snapshot})
                    elif (checked["public"].get("preview")
                          or checked["public"]["access"] == "LOGIN_REQUIRED"):
                        raise UrlIngestError("LOGIN_REQUIRED", "无法确认可用的试看范围。")
                if metadata.get("preview"):
                    downloaded = download_preview(source, run, metadata, prepared, original=True)
                else:
                    downloaded = download_original_video(source, run)
                video = downloaded.media_path
                store.artifact(run.name, "download/" + video.name, video, "media")
                metadata.update(title=downloaded.title, uploader=downloaded.uploader,
                                attribution=downloaded.attribution, download_audio_only=False)
                store.metadata(run.name, metadata, execution_id=execution_id)
                write_json(run / "input.json", metadata)
                status.update(title=downloaded.title, asr_performed=False)
                detail.update(output={"media": str(video)})
        else:
            source = prepare_transcript()
        if metadata.get("transcript_only"):
            update("TRANSCRIPT_READY")
        else:
            runner_options = dict(metadata.get("model_selection", {}))
            if metadata.get("model_recovery"):
                runner_options["model_recovery"] = metadata["model_recovery"]
            runner = None if native else PiRunner(
                review=metadata.get("report_inspection", False), **runner_options
            )
            if metadata.get("visual_enhancement", False) or native.get("screen_ocr"):
                update("VISUAL_ANALYSIS")
                if not native:
                    initialize_pi_config(PI_AGENT_DIR)
                with trace.span("visual", input={"artifact": "transcript.md"}) as detail:
                    needs_audio = native.get("verify") and native.get("native_media", True)
                    video = next(
                        (
                            p
                            for p in (run / "download").glob("source.*")
                            if p.suffix in {".mp4", ".mkv", ".webm"}
                        ),
                        None,
                    )
                    if metadata.get("download_audio_only") and not metadata.get("preview"):
                        video = None
                    if video is None and metadata.get("preview"):
                        # A cached transcript may have no local video. Stay within its scope.
                        media = download_preview(source, run, metadata, None, original=True)
                        video = media.media_path
                        store.artifact(run.name, "download/" + video.name, video, "media")
                    elif video is None:
                        media, reused = reuse_download(
                            source,
                            run,
                            request_subtitles=False,
                            audio_only=False,
                            database_path=store.path,
                        )
                        if media is None:
                            fetch = fetch_evidence_video if needs_audio else fetch_video
                            video = fetch(source, run)
                        else:
                            video = media.media_path
                            metadata["download_audio_only"] = False
                            store.metadata(run.name, metadata, execution_id=execution_id)
                            write_json(run / "input.json", metadata)
                        store.artifact(run.name, "download/" + video.name, video, "media")
                        for info in (run / "download").glob("*.info.json"):
                            store.document(run.name, "download/" + info.name, info.read_text())
                        detail.update(reused_from=reused)
                    if needs_audio:
                        require_aligned_tracks(video)
                    if not native:
                        try:
                            manifest = sample_frames(video, run, run / "canonical-transcript.jsonl")
                            invocation = describe_frames(
                                run,
                                provider=runner.provider,
                                model=runner.model,
                                thinking=runner.thinking,
                                api_key=runner.api_key,
                                agent_dir=PI_AGENT_DIR,
                            )
                            detail.update(
                                output={
                                    "frames": manifest["actual_frames"],
                                    "artifact": "visual/observations.jsonl",
                                },
                                request_seconds=invocation["request_seconds"],
                            )
                        finally:
                            store.capture(run, execution_id, names=VISUAL_DOCUMENTS)
                            for frame in (run / "visual" / "frames").glob("*.jpg"):
                                store.artifact(
                                    run.name, str(frame.relative_to(run)), frame, "resource"
                                )
            update("GENERATING")
            with trace.span(
                "agent",
                backend="next" if native else runner.provider,
                model=runner_options["model"] if native else runner.model,
                input={
                    "artifact": (
                        "download/" + video.name if native.get("original") else "transcript.md"
                    )
                },
            ) as detail:
                if native:
                    from .report_runtime.bridge import generate_report
                    from .report_runtime.container import isolated, run_isolated

                    try:
                        generate_next = run_isolated if isolated() else generate_report
                        session = generate_next(run, metadata, video)
                        detail.update(runtime="next", requests=len(session.calls))
                    finally:
                        names = ("next/receipt.json", "next/observations.json",
                                 "next/before-check.txt", "next/inspection.json")
                        if not (run / "cancel.requested").exists():
                            names += DRAFT_DOCUMENTS
                        store.capture(run, execution_id, names=names)
                else:
                    asyncio.run(runner.run(run))
                style_started = time.monotonic()
                style = {"status": "skipped"}
                if native:
                    for stage in session.stages:
                        if stage["name"] == "style":
                            style = {**stage, **runner_options}
                elif metadata.get("style_edit", True):
                    try:
                        style = edit_report(run, runner)
                    except Exception as exc:
                        recover_interrupted_style(run)
                        style = {
                            "status": "fallback",
                            "reason": "style_runtime_error",
                            "error_type": type(exc).__name__,
                        }
                elapsed = style.get("seconds", 0) if native else time.monotonic() - style_started
                status["style_edit"] = {
                    key: style[key] for key in ("status", "reason") if key in style
                }
                if "failure_reason" in style and "reason" not in status["style_edit"]:
                    status["style_edit"]["reason"] = style["failure_reason"]
                store.capture(run, execution_id, names=STYLE_DOCUMENTS)
                detail.update(output={"artifact": "report.html"},
                              style_edit=status["style_edit"],
                              style_model={key: style[key] for key in
                                           ("provider", "model", "thinking") if key in style},
                              style_elapsed_ms=round(elapsed * 1000, 3))
            report = run / "report.html"
            html = report.read_text()
            if metadata.get("preview"):
                html = mark_report(html, metadata["preview"])
                report.write_text(html)
            store.save_report(run, execution_id, html)
            for asset in (run / "assets").rglob("*"):
                if asset.is_file() and not asset.is_symlink():
                    store.artifact(run.name, str(asset.relative_to(run)), asset, "resource")
            if render_image:
                update("GENERATING_IMAGE")
                try:
                    with trace.span("render", input={"artifact": "report.html"}) as detail:
                        render_report_image(run)
                        store.artifact(run.name, "report.png", run / "report.png", "image")
                        detail.update(output={"artifact": "report.png"})
                except Exception as exc:
                    status["image_error"] = str(exc)
            update("RENDERED")
    except Exception as exc:
        if isinstance(exc, CloudAsrError):
            write_json(run / "asr-error.json", exc.to_dict())
            (run / "failure.log").write_text(str(exc))
        else:
            (run / "failure.log").write_text(traceback.format_exc())
        if isinstance(exc, CloudAsrError):
            category = "EXTERNAL_API_FAILURE"
        elif isinstance(exc, NativeFailure):
            category="EXTERNAL_MODEL_FAILURE"
        elif isinstance(exc, PiError):
            category = exc.category
        elif isinstance(exc, UrlIngestError):
            category = (
                "ENVIRONMENT_FAILURE" if "unavailable" in str(exc) else "EXTERNAL_API_FAILURE"
            )
        elif isinstance(exc, (AsrError, AudioExtractionError, OSError)):
            category = "ENVIRONMENT_FAILURE"
        else:
            category = "IMPLEMENTATION_FAILURE"
        code, message = category, str(exc)
        diagnostics = {}
        if isinstance(exc, NativeFailure) and exc.failure_category:
            diagnostics["failure_category"] = exc.failure_category
            native_codes = {
                "input_content_rejected": "MODEL_INPUT_REJECTED",
                "output_content_rejected": "MODEL_OUTPUT_REJECTED",
                "transient_provider_failure": "MODEL_CONNECTION_ERROR",
                "auth_or_quota_failure": "MODEL_AUTH_ERROR",
                "invalid_provider_request": "MODEL_REQUEST_REJECTED",
                "video_protocol_error": "VIDEO_PROTOCOL_ERROR",
            }
            if exc.failure_category in native_codes:
                code = native_codes[exc.failure_category]
            elif exc.failure_category == "execution_timeout":
                category = code = "EXECUTION_TIMEOUT"
            elif exc.failure_category == "original_evidence_incomplete":
                category, code = "REPORT_INVALID", "ORIGINAL_EVIDENCE_INCOMPLETE"
            elif exc.failure_category == "input_rejected":
                category = code = "INPUT_REJECTED"
        if isinstance(exc, RequestDeadline):
            category = code = "EXECUTION_TIMEOUT"
        elif isinstance(exc, MissingOriginalEvidence):
            category, code = "REPORT_INVALID", exc.code
        elif isinstance(exc, UnintelligibleContent):
            category, code = "INPUT_REJECTED", exc.code
        elif isinstance(exc, CloudAsrError):
            code, message = asr_failure(exc)
            diagnostics = {
                "http_status": exc.http_status,
                "provider_code": exc.provider_code,
                "failed_stage": exc.stage,
            }
        elif isinstance(exc, UrlIngestError):
            code = exc.category
            if code in {
                "VIDEO_DURATION_INVALID", "URL_INVALID", "ORIGINAL_VIDEO_INVALID", "NO_AUDIO_TRACK",
            }:
                category = "INPUT_REJECTED"
            elif code == "DOWNLOAD_ERROR" and str(exc) == "yt-dlp failed":
                message = "视频下载失败，可能是视频不可访问或下载服务异常，请稍后重试。"
        update("FAILED", error_category=category, error_code=code, error=message, **diagnostics)
    store.capture(run, execution_id)
    from .usage import record_statistics

    record_statistics(store, run, status)
    store.result(run.name, execution_id, status, exited=standalone)
    if standalone:
        store.release_caches(run.name, execution_id, status.get("error") or status["state"])
        store.finalize(run.name, execution_id, status)
    cleanup_media(run.parent, database_path=store.path, original_run_id=run.name)
    return status
