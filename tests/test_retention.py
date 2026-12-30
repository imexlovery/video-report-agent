import json
import os
import time

import pytest
from storage_fixtures import asr_data, import_fixtures, manifest

from video_report_agent import pipeline
from video_report_agent.retention import cleanup_cancelled_run, cleanup_media

sql_cleanup_media, sql_cleanup_cancelled = cleanup_media, cleanup_cancelled_run


def cleanup_media(root):
    import_fixtures(root)
    return sql_cleanup_media(root)


def cleanup_cancelled_run(run):
    import_fixtures(run.parent)
    return sql_cleanup_cancelled(run)


def make_run(root, name, state="RENDERED", age=0):
    run = root / name
    (run / "download").mkdir(parents=True)
    (run / "assets").mkdir()
    for name in (
        "download/source.mp4",
        "download/source.m4a",
        "download/visual.mp4",
        "audio.wav",
        "report.html",
        "transcript.md",
        "download/source.info.json",
        "download/visual.info.json",
        "download/source.zh.srt",
        "assets/image.png",
        "failure.log",
    ):
        (run / name).write_text("keep or remove")
    status = run / "status.json"
    status.write_text(json.dumps({"state": state}))
    timestamp = time.time() - age * 86400
    os.utime(status, (timestamp, timestamp))
    return run


def complete_transcript(run):
    metadata = {"video_id": "test", "asr_backend": "test", "asr_model": "test"}
    pipeline.write_json(run / "input.json", metadata)
    pipeline.write_json(run / "asr.json", asr_data("text"))
    (run / "canonical-transcript.jsonl").write_text(
        json.dumps(
            {
                "unit_id": "unit-1",
                "start_ms": 0,
                "end_ms": 1000,
                "canonical_text": "text",
            }
        )
        + "\n"
    )
    pipeline.write_json(run / "transcript-manifest.json", manifest(metadata["video_id"]))


@pytest.mark.parametrize("state", ["RENDERED", "FAILED", "CANCELLED"])
def test_media_older_than_seven_days_removed_and_transcript_preserved(tmp_path, monkeypatch, state):
    monkeypatch.delenv("MEDIA_KEEP_LAST", raising=False)
    monkeypatch.delenv("MEDIA_MAX_AGE_DAYS", raising=False)
    run = make_run(tmp_path, "complete", state, age=8)
    complete_transcript(run)
    cleanup_media(tmp_path)
    for name in ("download/source.mp4", "download/source.m4a", "download/visual.mp4", "audio.wav"):
        assert not (run / name).exists()
    for name in (
        "report.html",
        "transcript.md",
        "asr.json",
        "canonical-transcript.jsonl",
        "transcript-manifest.json",
        "input.json",
        "download/source.info.json",
        "download/visual.info.json",
        "download/source.zh.srt",
        "assets/image.png",
        "failure.log",
        "status.json",
    ):
        assert (run / name).exists()
    cleanup_media(tmp_path)


@pytest.mark.parametrize("state", ["RENDERED", "FAILED", "CANCELLED"])
def test_recent_media_kept_even_with_complete_transcript(tmp_path, monkeypatch, state):
    monkeypatch.delenv("MEDIA_KEEP_LAST", raising=False)
    monkeypatch.delenv("MEDIA_MAX_AGE_DAYS", raising=False)
    runs = [make_run(tmp_path, str(i), state, age=6) for i in range(25)]
    for run in runs:
        complete_transcript(run)
    cleanup_media(tmp_path)
    assert all((run / "download/source.m4a").exists() for run in runs)
    assert all((run / "download/visual.mp4").exists() for run in runs)
    assert all((run / "audio.wav").exists() for run in runs)


def test_active_media_and_disabled_age_limit_are_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_KEEP_LAST", "0")
    active = make_run(tmp_path, "active", "TRANSCRIBING", age=400)
    old = make_run(tmp_path, "old", age=8)
    monkeypatch.setenv("MEDIA_MAX_AGE_DAYS", "0")
    cleanup_media(tmp_path)
    assert (old / "audio.wav").exists()
    monkeypatch.setenv("MEDIA_MAX_AGE_DAYS", "7")
    cleanup_media(tmp_path)
    assert (active / "audio.wav").exists()
    assert not (old / "audio.wav").exists()


def test_cancel_keeps_reusable_inputs_and_removes_partial_outputs(tmp_path):
    run = pipeline.create_run(tmp_path, "BV1cZ8x6sEhF")
    metadata = json.loads((run / "input.json").read_text())
    (run / "download").mkdir()
    (run / "download/source.m4a").write_bytes(b"media")
    pipeline.write_json(
        run / "download/source.info.json",
        {"title": "Test", "uploader": "UP", "duration": 60},
    )
    (run / "download/source.m4a.part").write_bytes(b"partial")
    unit = {"unit_id": "unit-1", "start_ms": 0, "end_ms": 1000, "canonical_text": "text"}
    (run / "canonical-transcript.jsonl").write_text(json.dumps(unit) + "\n")
    (run / "source-text-events.jsonl").write_text("{}\n")
    pipeline.write_json(run / "asr.json", asr_data("text"))
    (run / "transcript.md").write_text("text")
    pipeline.write_json(run / "transcript-manifest.json", manifest(metadata["video_id"], full=True))
    for name in ("audio.wav", "report.html", "report.png", "pi.events.jsonl", "asr-task.json"):
        (run / name).write_text("partial")
    (run / "sessions").mkdir()
    (run / "sessions/partial.jsonl").write_text("partial")

    pipeline.write_json(run / "status.json", {"state": "CANCELLED"})
    cleanup_cancelled_run(run)

    for name in (
        "download/source.m4a",
        "audio.wav",
        "download/source.info.json",
        "asr.json",
        "canonical-transcript.jsonl",
        "source-text-events.jsonl",
        "transcript-manifest.json",
        "transcript.md",
        "input.json",
        "status.json",
    ):
        assert (run / name).exists()
    for name in (
        "download/source.m4a.part",
        "report.html",
        "report.png",
        "pi.events.jsonl",
        "asr-task.json",
        "sessions",
    ):
        assert not (run / name).exists()


def test_cancel_removes_incomplete_download_and_transcript(tmp_path):
    run = pipeline.create_run(tmp_path, "BV1cZ8x6sEhF")
    (run / "download").mkdir()
    (run / "download/source.m4a.part").write_bytes(b"partial")
    (run / "asr.json").write_text("{}")
    (run / "canonical-transcript.jsonl").write_text("")
    (run / "audio.wav").write_bytes(b"partial")

    cleanup_cancelled_run(run)

    assert not (run / "download").exists()
    assert not (run / "asr.json").exists()
    assert not (run / "canonical-transcript.jsonl").exists()
    assert not (run / "audio.wav").exists()
    assert (run / "input.json").exists()
    assert (run / "status.json").exists()


def test_cancel_keeps_completed_asr_before_transcript_is_ready(tmp_path):
    run = pipeline.create_run(tmp_path, "BV1cZ8x6sEhF")
    (run / "download").mkdir()
    (run / "download/source.m4a").write_bytes(b"media")
    pipeline.write_json(
        run / "download/source.info.json", {"title": "Test", "uploader": "UP", "duration": 60}
    )
    (run / "audio.wav").write_bytes(b"audio")
    pipeline.write_json(run / "status.json", {"state": "CANCELLED"})
    pipeline.write_json(run / "asr.json", asr_data("text"))
    (run / "canonical-transcript.jsonl").write_text("")

    cleanup_cancelled_run(run)

    assert (run / "download/source.m4a").exists()
    assert (run / "audio.wav").exists()
    assert (run / "asr.json").exists()
    assert not (run / "canonical-transcript.jsonl").exists()


def test_only_terminal_upload_scratch_is_immediate(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_MAX_AGE_DAYS", "7")
    monkeypatch.setenv("MEDIA_KEEP_LAST", "0")
    for state in ["RENDERED", "FAILED", "RUNNING"]:
        run = make_run(tmp_path, state, state=state)
        part = run / "next/.astra-abc/part-0.mp4"
        part.parent.mkdir(parents=True)
        part.write_bytes(b"temporary")
    cleanup_media(tmp_path)
    for state in ["RENDERED", "FAILED", "RUNNING"]:
        run = tmp_path / state
        assert (run / "download/source.mp4").exists()
        assert (run / "next/.astra-abc/part-0.mp4").exists() == (state == "RUNNING")


@pytest.mark.parametrize("state", ["RENDERED", "FAILED", "CANCELLED"])
def test_original_media_expires_even_without_age_limit(tmp_path, monkeypatch, state):
    monkeypatch.setenv("MEDIA_MAX_AGE_DAYS", "0")
    monkeypatch.setenv("MEDIA_KEEP_LAST", "0")
    original = make_run(tmp_path, "original", state)
    normal = make_run(tmp_path, "normal", state)
    active = make_run(tmp_path, "active", "GENERATING")
    leftovers = (
        "source.f12.webm", "source.m4a.part-Frag2", "source.mp4.part", "source.ytdl",
        "source.flv", "source.3gp", "source.temp.mov", "source.f250.weba",
    )
    for run in (original, normal, active):
        pipeline.write_json(run / "input.json", {
            "next_runtime": {"original": run != normal},
            "model_selection": {"model": "gpt-6.3-astra"},
        })
        for name in leftovers:
            (run / "download" / name).write_bytes(b"fixture")
    store = import_fixtures(tmp_path)
    for _ in range(2):
        sql_cleanup_media(tmp_path)
    for name in ("source.mp4", "source.m4a", "visual.mp4", *leftovers):
        assert not (original / "download" / name).exists()
        for run in (normal, active):
            assert (run / "download" / name).exists()
    assert not (original / "audio.wav").exists()
    for name in ("report.html", "assets/image.png", "download/source.info.json",
                 "download/source.zh.srt", "failure.log"):
        assert (original / name).exists()
    with store.read() as db:
        assert dict(db.execute(
            "SELECT run_id, available FROM artifacts WHERE name='download/source.mp4'"
        )) == {"original": 0, "normal": 1, "active": 1}


def test_cancel_never_reuses_original_download(tmp_path):
    run = make_run(tmp_path, "original", "CANCELLED")
    pipeline.write_json(run / "input.json", {
        "next_runtime": {"original": True}, "url": "BV1cZ8x6sEhF"
    })
    pipeline.write_json(run / "download/source.info.json",
                        {"title": "Test", "uploader": "UP", "duration": 60})
    cleanup_cancelled_run(run)
    assert not (run / "download/source.mp4").exists()
    assert (run / "status.json").exists()


def test_original_cleanup_retries_failed_unlink_without_losing_report(tmp_path, monkeypatch):
    run = make_run(tmp_path, "original")
    pipeline.write_json(run / "input.json", {"next_runtime": {"original": True}})
    media = run / "download/source.mp4"
    store = import_fixtures(tmp_path)
    unlink = type(media).unlink

    def blocked(path, **kwargs):
        if path == media:
            raise PermissionError("busy")
        return unlink(path, **kwargs)

    def available():
        with store.read() as db:
            return db.execute(
                "SELECT available FROM artifacts WHERE run_id=? AND name='download/source.mp4'",
                (run.name,),
            ).fetchone()[0]

    with monkeypatch.context() as patch:
        patch.setattr(type(media), "unlink", blocked)
        sql_cleanup_media(tmp_path, original_run_id=run.name)
    assert media.exists() and available() == 1
    assert store.run(run.name)["status"]["state"] == "RENDERED"
    sql_cleanup_media(tmp_path)
    assert not media.exists() and available() == 0
    assert store.html(run.name) == "keep or remove"


@pytest.mark.parametrize("state,age,remove", [
    ("FAILED", 8, True), ("DOWNLOADING", 8, False), ("FAILED", 1, False),
])
def test_partial_downloads_follow_retention(tmp_path, monkeypatch, state, age, remove):
    monkeypatch.setenv("MEDIA_MAX_AGE_DAYS", "7")
    run = make_run(tmp_path, "example", state, age)
    staging = run / "download/.evidence-12345678/download"
    staging.mkdir(parents=True)
    (staging / "source.mp4.part").touch()
    keep = run / "download/user-notes"
    keep.mkdir()
    (keep / "notes.txt").touch()
    (run / "download/.evidence-link").symlink_to(keep, target_is_directory=True)
    names = ("source.mp4.part", "source.m4a.part-Frag15", "source.mp4.ytdl",
             "visual.webm", "visual.mkv")
    for name in names:
        (run / "download" / name).touch()
    cleanup_media(tmp_path)
    assert staging.parent.exists() != remove
    assert (keep / "notes.txt").exists()
    assert (run / "download/visual.info.json").exists()
    for name in names:
        assert (run / "download" / name).exists() != remove
    assert (run / "download/source.zh.srt").exists()


def test_cleanup_database_failure_is_logged_and_retryable(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("MEDIA_MAX_AGE_DAYS", "7")
    run = make_run(tmp_path, "example", age=8)
    store = import_fixtures(tmp_path)
    with store.transaction() as db:
        db.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON artifacts "
                   "BEGIN SELECT RAISE(ABORT, 'write failed'); END")
    sql_cleanup_media(tmp_path)
    assert "write failed" in caplog.text
    with store.transaction() as db:
        db.execute("DROP TRIGGER reject_update")
    sql_cleanup_media(tmp_path)
    with store.read() as db:
        assert not db.execute("SELECT 1 FROM artifacts WHERE kind='media' AND available").fetchone()
    assert (run / "report.html").exists()


def test_evidence_folder_rmtree_failure_does_not_abort_remaining_cleanup(
    tmp_path, monkeypatch, caplog
):
    import shutil

    monkeypatch.setenv("MEDIA_MAX_AGE_DAYS", "7")
    monkeypatch.setenv("MEDIA_KEEP_LAST", "0")
    first = make_run(tmp_path, "first", age=8)
    second = make_run(tmp_path, "second", age=9)

    blocked_dir = first / "download/.evidence-11111111"
    sibling_dir = first / "download/.evidence-22222222"
    other_dir = second / "download/.evidence-33333333"
    for folder in (blocked_dir, sibling_dir, other_dir):
        (folder / "download").mkdir(parents=True)
        (folder / "download/part.mp4").write_bytes(b"temp")

    real_rmtree = shutil.rmtree

    def guarded_rmtree(path, *args, **kwargs):
        if path == blocked_dir:
            raise PermissionError("busy")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("video_report_agent.retention.shutil.rmtree", guarded_rmtree)
    cleanup_media(tmp_path)

    assert blocked_dir.exists()
    assert "busy" in caplog.text
    assert not sibling_dir.exists()
    assert not (first / "download/source.mp4").exists()
    assert not (first / "audio.wav").exists()
    assert not other_dir.exists()
    assert not (second / "download/source.mp4").exists()
    assert (first / "report.html").exists()
    assert (second / "report.html").exists()
