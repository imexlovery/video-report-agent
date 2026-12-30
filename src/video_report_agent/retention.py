"""Prune terminal runs' media while retaining reports and source text."""

import json
import logging
import os
import shutil
import sqlite3
import time
from pathlib import Path

from .ingest import UrlIngestError, _metadata, validate_bilibili_url
from .reuse import validated_asr, validated_transcript
from .storage import TERMINAL, Store

MEDIA_SUFFIXES = {
    ".mp4",
    ".m4a",
    ".webm",
    ".opus",
    ".mp3",
    ".ogg",
    ".aac",
    ".flac",
    ".wav",
    ".mkv",
}


def _download_fragment(path: Path) -> bool:
    return path.suffix == ".ytdl" or ".part" in path.suffixes or ".part-Frag" in path.name


def cleanup_upload_scratch(run: Path) -> None:
    """A killed encoder cannot run its TemporaryDirectory cleanup."""
    output = run / "next"
    if not output.is_symlink():
        for folder in output.glob(".astra-*"):
            if folder.is_dir() and not folder.is_symlink():
                shutil.rmtree(folder, ignore_errors=True)


def cleanup_original_media(store: Store, run_id: str | None = None) -> None:
    """Remove only finalized original-video downloads. A sweep retries interrupted cleanup."""
    query = (
        "SELECT id,workspace FROM runs WHERE finalized=1 "
        "AND json_type(input_json,'$.next_runtime.original')='true' "
        "AND json_extract(status_json,'$.state') IN ('RENDERED','FAILED','CANCELLED')"
    )
    if run_id is not None:
        query += " AND id=?"
    try:
        with store.read() as db:
            rows = db.execute(query, (run_id,) if run_id is not None else ()).fetchall()
            if not rows:
                return
            # A failed remux may leave any supported input container, not just MP4.
            from yt_dlp.utils import MEDIA_EXTENSIONS

            extensions = {*MEDIA_EXTENSIONS.video, *MEDIA_EXTENSIONS.audio, "ts", "m4s", "ytdl"}
            for row in rows:
                run = Path(row["workspace"])
                download = run / "download"
                if run.is_symlink() or download.is_symlink():
                    continue
                cleanup_upload_scratch(run)
                # yt-dlp may fail before artifact registration or leave separate tracks.
                paths = [run / "audio.wav", download / "visual.mp4"]
                for path in download.glob("source.*"):
                    if (
                        path.suffix[1:].lower() in extensions
                        or _download_fragment(path)
                    ):
                        paths.append(path)
                for path in paths:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        logging.exception("Could not remove original media: %s", path)
                # A crash may have happened between unlink and marking the artifact gone.
                media = db.execute(
                    "SELECT name FROM artifacts WHERE run_id=? AND kind='media' AND available=1",
                    (row["id"],),
                ).fetchall()
                missing = [
                    (row["id"], item["name"]) for item in media
                    if not (run / item["name"]).is_file()
                ]
                if missing:
                    with store.transaction() as write:
                        write.executemany(
                            "UPDATE artifacts SET available=0 WHERE run_id=? AND name=?", missing
                        )
    except (OSError, sqlite3.Error):
        # Media housekeeping must never undo a successful delivery or settlement.
        logging.exception("Could not finish original media cleanup")


def cleanup_media(root: Path, *, database_path=None, original_run_id=None) -> None:
    """Original downloads expire on completion. Other media keep the configured limits."""
    try:
        store = Store(database_path or root / "state.sqlite3", initialize=False)
        if not store.path.exists():
            return
        cleanup_original_media(store, original_run_id)
        keep = int(os.getenv("MEDIA_KEEP_LAST", "0"))
        days = int(os.getenv("MEDIA_MAX_AGE_DAYS", "7"))
        trace_days = int(os.getenv("PI_TRACE_FULL_MAX_AGE_DAYS", "7"))
        if keep < 0 or days < 0 or trace_days < 0:
            raise ValueError("media retention limits must be non-negative")
        terminal = []
        with store.read() as db:
            for row in db.execute("SELECT workspace,status_json,updated_at FROM runs"):
                status = json.loads(row["status_json"])
                if status.get("state") in TERMINAL:
                    terminal.append(
                        (status.get("finished_at") or row["updated_at"], Path(row["workspace"]))
                    )
        cutoff = time.time() - days * 86400
        for index, (finished, run) in enumerate(sorted(terminal, reverse=True)):
            cleanup_upload_scratch(run)
            # Only the opt-in raw stream expires; compact traces remain usable.
            raw = run / "pi.raw.events.jsonl"
            if trace_days and finished < time.time() - trace_days * 86400:
                raw.unlink(missing_ok=True)
            if not ((keep and index >= keep) or (days and finished < cutoff)):
                continue
            # Keep subtitles, metadata, report assets and all diagnostic text.
            paths = [run / "audio.wav"]
            download = run / "download"
            if not run.is_symlink() and not download.is_symlink():
                for folder in download.glob(".evidence-????????"):
                    if not folder.is_symlink() and (folder / "download").is_dir():
                        try:
                            shutil.rmtree(folder)
                        except OSError:
                            logging.exception("Could not remove expired media: %s", folder)
                paths.extend(download / ("visual" + ext) for ext in MEDIA_SUFFIXES)
                paths.extend(
                    path for path in download.glob("source*")
                    if path.suffix in MEDIA_SUFFIXES
                    or (path.name.startswith("source.") and _download_fragment(path))
                )
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                    with store.transaction() as db:
                        db.execute(
                            "UPDATE artifacts SET available=0 WHERE path=?", (str(path.resolve()),)
                        )
                except OSError:
                    logging.exception("Could not remove expired media: %s", path)
    except (OSError, ValueError, sqlite3.Error):
        # A housekeeping failure must not change a report's successful status.
        logging.exception("Media cleanup failed")


def cleanup_cancelled_run(run: Path, *, database_path=None) -> None:
    """Keep only complete reusable inputs and small run diagnostics after cancellation."""
    store = Store(database_path or run.parent / "state.sqlite3", initialize=False)
    metadata = store.run(run.name)["input"]
    store.export(run.name, include_report=False)

    keep = {
        "input.json",
        "status.json",
        "queue.json",
        "run.trace.jsonl",
        "worker.log",
        "download.log",
        "cancel.requested",
    }

    download = run / "download"
    try:
        if (metadata.get("next_runtime") or {}).get("original") is True:
            raise UrlIngestError("DOWNLOAD_ERROR", "original downloads are not reusable")
        source = validate_bilibili_url(metadata["url"])
        info = download / "source.info.json"
        audio_only = metadata.get("transcript_mode", "asr-only") == "asr-only"
        media = next(
            (
                path
                for path in sorted(download.glob("source.*"))
                if path.is_file()
                and path.stat().st_size
                and path.suffix in MEDIA_SUFFIXES
                and (audio_only or path.suffix in {".mp4", ".mkv", ".webm"})
            ),
            None,
        )
        if media is None or not info.is_file():
            raise UrlIngestError("DOWNLOAD_ERROR", "incomplete download")
        _metadata(info, source)
        reusable_download = {media.name, info.name}
        reusable_download.update(
            path.name
            for path in download.glob("source.*")
            if path.suffix in {".srt", ".vtt", ".ass"} and path.is_file()
        )
        for path in download.iterdir():
            if path.name not in reusable_download:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
        keep.add("download")
    except (OSError, KeyError, UrlIngestError):
        shutil.rmtree(download, ignore_errors=True)

    validated = validated_transcript(run, metadata) if metadata else None
    if validated is not None:
        names, _ = validated
        keep.update(names)
        keep.add("transcript.md")
    elif metadata and validated_asr(run, metadata) is not None:
        keep.add("asr.json")

    if "download" in keep:
        keep.add("audio.wav")

    for path in run.iterdir():
        if path.name in keep:
            continue
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            logging.exception("Could not remove cancelled-run artifact: %s", path)
    with store.transaction() as db:
        for row in db.execute(
            "SELECT name,path,kind FROM artifacts WHERE run_id=?", (run.name,)
        ).fetchall():
            store.artifact(run.name, row["name"], Path(row["path"]), row["kind"], db=db)
    cleanup_media(run.parent, database_path=store.path, original_run_id=run.name)
