"""Reuse completed local input artifacts across independent report runs."""

import errno
import json
import os
import time
from pathlib import Path

from pydantic import ValidationError

from .audio import UnreadableMediaError, has_audio_track
from .ingest import (
    DownloadResult,
    NoAudioTrackError,
    UrlIngestError,
    _metadata,
    subtitle_snapshot_name,
)
from .run_files import write_text_atomic
from .schemas import AsrSegment
from .storage import TRANSCRIPT_FILES, CacheProductionFailed, Store, encode
from .transcript_foundation import FUSION_VERSION, NORMALIZER_VERSION

ASR_FIELDS = (
    "asr_backend",
    "asr_provider",
    "asr_model",
    "asr_language",
    "asr_parameters",
    "asr_base_url",
)


def previous_runs(run: Path, video_id: str, *, database_path=None):
    store = Store(database_path or run.parent / "state.sqlite3", initialize=False)
    with store.read() as db:
        rows = db.execute(
            "SELECT id,workspace,input_json FROM runs WHERE video_id=? "
            "AND id<>? ORDER BY created_at,id",
            (video_id, run.name),
        ).fetchall()
    for row in rows:
        yield Path(row["workspace"]), json.loads(row["input_json"])


def cache_key(kind, metadata, documents=None):
    identity = {"video_id": metadata["video_id"], "processing_version": 1}
    if metadata.get("preview"):
        identity["preview"] = metadata["preview"]
    if kind == "download":
        identity.update(
            audio_only=bool(metadata.get("transcript_sources"))
            or metadata.get("transcript_mode") == "auto"
            or metadata.get("transcript_mode", "asr-only") == "asr-only",
            request_subtitles=metadata.get("transcript_mode") == "fused",
        )
    else:
        identity.update({key: metadata.get(key) for key in ASR_FIELDS})
    if kind == "transcript":
        selected = metadata.get("resolved_transcript_sources") or metadata.get("transcript_sources")
        if selected:
            identity["selected_sources"] = selected
            identity["subtitle_snapshot"] = (documents or {}).get(
                subtitle_snapshot_name(metadata["video_id"])
            )
        identity.update(
            {
                key: metadata.get(key, default)
                for key, default in {
                    "transcript_mode": "asr-only",
                    "ocr_mode": "off",
                    "ocr_roi": None,
                    "ocr_backend": None,
                    "ocr_model": None,
                }.items()
            }
        )
        identity.update(normalizer_version=NORMALIZER_VERSION, fusion_version=FUSION_VERSION)
        subtitle = metadata.get("subtitle_file")
        identity["subtitle_provided"] = bool(subtitle)
        identity["subtitle_format"] = Path(subtitle).suffix if subtitle else None
        identity["subtitle_content"] = (documents or {}).get(subtitle) if subtitle else None
        identity["downloaded_subtitles"] = (
            {
                name: body
                for name, body in (documents or {}).items()
                if name.startswith("download/") and Path(name).suffix in {".srt", ".vtt", ".ass"}
            }
            if metadata.get("transcript_mode") == "fused"
            else {}
        )
    return encode(identity)


def acquire_cache(store, kind, key, run, execution_id):
    def check_wait():
        if (run / "cancel.requested").exists():
            raise CacheProductionFailed("Cancelled while waiting for input cache")
        deadline = float(os.getenv("VIDEO_REPORT_RUN_DEADLINE", "inf"))
        if time.monotonic() >= deadline:
            raise CacheProductionFailed("Execution deadline reached while waiting for input cache")

    check_wait()
    disposition, row = store.claim_cache(kind, key, run.name, execution_id)
    if disposition != "WAIT":
        return disposition, row
    producer, execution = row["producer_run"], row["execution_id"]
    while True:
        check_wait()
        store.reconcile_producer(producer, execution)
        row = store.cache(kind, key)
        if row["execution_id"] != execution or row["state"] == "FAILED":
            # The cache stores a message. Use the exact producer's result for the code.
            record = store.run(producer)
            if (record["result_execution_id"] == execution
                    and (record["result"] or {}).get("error_code") == "NO_AUDIO_TRACK"):
                raise NoAudioTrackError()
            raise CacheProductionFailed(row.get("error") or "Input cache producer failed")
        if row["state"] == "READY":
            return "READY", row
        time.sleep(0.1)


def same_asr_config(previous: dict, metadata: dict) -> bool:
    return bool(previous.get("asr_backend")) and all(
        previous.get(key) == metadata.get(key) for key in ASR_FIELDS
    )


def validated_asr(candidate: Path, metadata: dict):
    try:
        previous = json.loads((candidate / "input.json").read_text())
        payload = json.loads((candidate / "asr.json").read_text())
        if not same_asr_config(previous, metadata) or not valid_asr_payload(payload):
            return None
        return candidate / "asr.json"
    except (OSError, ValueError, TypeError, AttributeError, ValidationError):
        return None


def valid_asr_payload(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("segments"), list):
        return False
    try:
        # Filtering may leave gaps in source ordinals, never duplicates or reversals.
        parsed = [AsrSegment.model_validate(segment) for segment in payload["segments"]]
        return bool(parsed) and all(a.ordinal < b.ordinal for a, b in zip(parsed, parsed[1:]))
    except (ValueError, KeyError, TypeError, ValidationError):
        return False


def reuse_asr(run: Path, metadata: dict, *, database_path=None):
    store = Store(database_path or run.parent / "state.sqlite3", initialize=False)
    key = cache_key("asr", metadata)
    row = store.cache("asr", key)
    if not row or row["state"] != "READY":
        return None
    try:
        payload = json.loads(row["payload_json"])
    except (ValueError, TypeError):
        payload = None
    if not (
        row["producer_run"] and isinstance(payload, dict) and valid_asr_payload(payload.get("asr"))
    ):
        store.invalidate_corrupt_cache(row)
        return None
    body = encode(payload["asr"])
    write_text_atomic(run / "asr.json", body)
    store.document(run.name, "asr.json", body)
    store.use_cache(run.name, "asr", key, row["producer_run"])
    return row["producer_run"]


def validated_transcript(candidate: Path, metadata: dict):
    """Return the reusable transcript files and units, or ``None``."""
    try:
        manifest = json.loads((candidate / "transcript-manifest.json").read_text())
        if (
            not isinstance(manifest, dict)
            or not isinstance(manifest.get("artifacts"), dict)
            or manifest.get("status")
            not in (
                {"READY", "DEGRADED"}
                if (metadata.get("transcript_sources") or metadata.get("transcript_mode") == "auto")
                else {"READY"}
            )
            or manifest.get("video_id") != metadata["video_id"]
            or manifest.get("transcript_mode") != metadata.get("transcript_mode", "asr-only")
            or manifest.get("normalizer_version") != NORMALIZER_VERSION
            or manifest.get("fusion_version") != FUSION_VERSION
        ):
            return None
        selected = metadata.get("resolved_transcript_sources") or metadata.get("transcript_sources")
        if selected and manifest.get("selected_sources") != selected:
            return None
        needs_asr = selected is None or manifest["source_status"]["asr"]["status"] == "READY"
        if needs_asr and validated_asr(candidate, metadata) is None:
            return None
        names = list(manifest["artifacts"].values()) + (["asr.json"] if needs_asr else [])
        if metadata.get("transcript_mode") == "auto" or (
            selected and any(s != "asr" for s in selected)
        ):
            names.append(subtitle_snapshot_name(metadata["video_id"]))
        if any(Path(name).name != name or not (candidate / name).is_file() for name in names):
            return None
        units = [
            json.loads(line)
            for line in (candidate / "canonical-transcript.jsonl").read_text().splitlines()
        ]
        if not units or len(units) != manifest["canonical_unit_count"]:
            return None
        return names, units
    except (OSError, ValueError, KeyError, TypeError):
        return None


def reuse_download(
    source, run: Path, *, request_subtitles: bool, audio_only: bool = False, database_path=None,
    preview=None,
):
    store = Store(database_path or run.parent / "state.sqlite3", initialize=False)
    for candidate, metadata in previous_runs(run, source.video_id, database_path=store.path):
        if metadata.get("preview") != preview or not metadata.get("asr_model"):
            continue
        if request_subtitles and metadata.get("transcript_mode", "asr-only") != "fused":
            continue
        if not audio_only and metadata.get("download_audio_only"):
            continue
        with store.read() as db:
            media_rows = db.execute(
                "SELECT * FROM artifacts WHERE run_id=? AND kind='media' "
                "AND name LIKE 'download/source.%' "
                "AND available=1 ORDER BY name",
                (candidate.name,),
            ).fetchall()
            documents = store.documents(candidate.name, db=db)
        info_body = documents.get("download/source.info.json")
        if not info_body:
            continue
        for row in media_rows:
            media = Path(row["path"])
            try:
                available = media.is_file() and media.stat().st_size
            except FileNotFoundError:
                available = False
            if not available:
                store.artifact(candidate.name, row["name"], media, "media")
                continue
            if not audio_only and media.suffix not in {".mp4", ".mkv", ".webm"}:
                continue
            if audio_only or request_subtitles:
                try:
                    if not has_audio_track(media):
                        continue
                except UnreadableMediaError:
                    # A damaged historical artifact cannot satisfy this request.
                    continue
            target = run / "download"
            target.mkdir(exist_ok=True)
            linked = target / media.name
            try:
                os.link(media, linked)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                continue
            info = target / "source.info.json"
            write_text_atomic(info, info_body)
            try:
                title, uploader, attribution = _metadata(info, source)
            except UrlIngestError:
                linked.unlink(missing_ok=True)
                info.unlink(missing_ok=True)
                continue
            for name, body in documents.items():
                if name.startswith("download/"):
                    (run / name).write_text(body)
                    store.document(run.name, name, body)
            store.artifact(run.name, "download/" + media.name, target / media.name, "media")
            return DownloadResult(
                source, target / media.name, info, title, uploader, attribution, ()
            ), candidate.name
    return None, None


def transcript_documents(documents):
    """Share only generated transcript artifacts. Input subtitles belong to their run."""
    return {
        name: body
        for name, body in documents.items()
        if name in TRANSCRIPT_FILES or (
            name.startswith("download/source.")
            and "/" not in name.removeprefix("download/")
            and Path(name).suffix in {".srt", ".vtt", ".ass"}
        )
    }


def reuse_transcript(run: Path, metadata: dict, *, database_path=None, key=None):
    store = Store(database_path or run.parent / "state.sqlite3", initialize=False)
    key = key or cache_key("transcript", metadata, store.documents(run.name))
    row = store.cache("transcript", key)
    if not row or row["state"] != "READY":
        return None
    payload = json.loads(row["payload_json"])
    for name, body in transcript_documents(payload["documents"]).items():
        store.document(run.name, name, body)
        target = run / name
        target.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(target, body)
    metadata.update(
        {
            key: payload["metadata"][key]
            for key in ("title", "uploader", "attribution", "download_audio_only")
            if key in payload["metadata"]
        }
    )
    current_description = metadata.get("description")
    cached_description = payload["metadata"].get("description")
    if (not isinstance(current_description, str) or not current_description.strip()) and (
        isinstance(cached_description, str) and cached_description.strip()
    ):
        metadata["description"] = cached_description
    store.use_cache(run.name, "transcript", key, row["producer_run"])
    return row["producer_run"]
