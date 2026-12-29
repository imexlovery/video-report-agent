import errno
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest
from storage_fixtures import import_fixtures

from video_report_agent import pi as pi_module
from video_report_agent import pipeline
from video_report_agent.asr import DEFAULT_ASR_MODEL, AsrRun, normalize_asr_segments
from video_report_agent.ingest import validate_bilibili_url
from video_report_agent.retention import cleanup_media
from video_report_agent.reuse import reuse_download, reuse_transcript, validated_asr
from video_report_agent.transcript_foundation import FUSION_VERSION, NORMALIZER_VERSION

URL = "https://www.bilibili.com/video/BV1cZ8x6sEhF/"


@pytest.fixture(autouse=True)
def import_legacy_fixtures(monkeypatch):
    original = pipeline.generate

    def generate(run, **options):
        import_fixtures(run.parent)
        return original(run, **options)

    monkeypatch.setattr(pipeline, "generate", generate)


sql_reuse_transcript, sql_reuse_download = reuse_transcript, reuse_download
sql_cleanup_media = cleanup_media


def reuse_transcript(run, metadata):
    import_fixtures(run.parent)
    return sql_reuse_transcript(run, metadata)


def reuse_download(source, run, **options):
    import_fixtures(run.parent)
    return sql_reuse_download(source, run, **options)


def cleanup_media(root):
    import_fixtures(root)
    return sql_cleanup_media(root)


def built_fixture(run, unit):
    metadata = json.loads((run / "input.json").read_text())
    (run / "canonical-transcript.jsonl").write_text(json.dumps(vars(unit)) + "\n")
    (run / "source-text-events.jsonl").write_text("{}\n")
    pipeline.write_json(
        run / "transcript-manifest.json",
        {
            "status": "READY",
            "video_id": metadata["video_id"],
            "transcript_mode": "asr-only",
            "normalizer_version": NORMALIZER_VERSION,
            "fusion_version": FUSION_VERSION,
            "canonical_unit_count": 1,
            "artifacts": {"canonical_transcript": "canonical-transcript.jsonl"},
        },
    )
    return SimpleNamespace(canonical_units=[unit]), {}, {}


@pytest.fixture
def completed(tmp_path):
    run = pipeline.create_run(tmp_path, URL)
    metadata = json.loads((run / "input.json").read_text())
    metadata.update(asr_model=DEFAULT_ASR_MODEL, title="Test", attribution="Bilibili")
    pipeline.write_json(run / "input.json", metadata)
    (run / "download").mkdir()
    (run / "download/source.mp4").write_bytes(b"video")
    pipeline.write_json(
        run / "download/source.info.json", {"title": "Test", "uploader": "UP", "duration": 60}
    )
    unit = {"unit_id": "unit-000001", "start_ms": 0, "end_ms": 1000, "canonical_text": "hello"}
    (run / "canonical-transcript.jsonl").write_text(json.dumps(unit) + "\n")
    (run / "source-text-events.jsonl").write_text("{}\n")
    pipeline.write_json(
        run / "asr.json",
        {"segments": [{"ordinal": 0, "start_ms": 0, "end_ms": 1000, "text": "hello", "words": []}]},
    )
    pipeline.write_json(
        run / "transcript-manifest.json",
        {
            "status": "READY",
            "video_id": metadata["video_id"],
            "transcript_mode": "asr-only",
            "normalizer_version": NORMALIZER_VERSION,
            "fusion_version": FUSION_VERSION,
            "canonical_unit_count": 1,
            "artifacts": {
                "canonical_transcript": "canonical-transcript.jsonl",
                "source_text_events": "source-text-events.jsonl",
                "transcript_manifest": "transcript-manifest.json",
            },
        },
    )
    # A failed report must not invalidate completed transcription.
    pipeline.write_json(run / "status.json", {"state": "FAILED"})
    return run, metadata


@pytest.mark.parametrize(
    "source_mode,target_mode",
    [
        ("standard", "brief"),
        ("brief", "standard"),
        ("brief", None),
    ],
)
@pytest.mark.parametrize("gapped_ordinals", [False, True])
@pytest.mark.parametrize("media_pruned", [False, True])
def test_pipeline_reuses_inputs_and_generates_new_report(
    completed,
    monkeypatch,
    source_mode,
    target_mode,
    media_pruned,
    gapped_ordinals,
):
    previous, metadata = completed
    if gapped_ordinals:
        normalized = normalize_asr_segments(
            [
                {"start": 0, "end": 1, "text": "hello"},
                {"start": 1, "end": 2, "text": " "},
                {"start": 2, "end": 3, "text": "world"},
            ]
        )
        pipeline.write_json(
            previous / "asr.json",
            {
                "segments": [segment.model_dump() for segment in normalized.segments],
            },
        )
    metadata.update(report_mode=source_mode, uploader="UP")
    pipeline.write_json(previous / "input.json", metadata)
    info = previous / "download/source.info.json"
    source_info = json.loads(info.read_text())
    source_info["description"] = "Original description"
    pipeline.write_json(info, source_info)
    if media_pruned:
        monkeypatch.setenv("MEDIA_KEEP_LAST", "0")
        monkeypatch.setenv("MEDIA_MAX_AGE_DAYS", "7")
        expired = time.time() - 8 * 86400
        os.utime(previous / "status.json", (expired, expired))
        cleanup_media(previous.parent)
        assert not (previous / "download/source.mp4").exists()
    run = pipeline.create_run(
        previous.parent,
        URL + "?p=1&share_source=copy",
        report_mode=target_mode or "standard",
        style_edit=False,
    )
    original_input = json.loads((run / "input.json").read_text())
    if target_mode is None:
        original_input.pop("report_mode")
        pipeline.write_json(run / "input.json", original_input)

    def unexpected(*args, **kwargs):
        pytest.fail("download/FFmpeg/Whisper/build must be skipped")

    for name in (
        "download_bilibili_video",
        "reuse_download",
        "extract_audio",
        "transcribe_audio",
        "build_transcript",
    ):
        monkeypatch.setattr(pipeline, name, unexpected)

    async def generate_report(current):
        assert current == run
        assert "hello" in (current / "transcript.md").read_text()
        (current / "report.html").write_text("fresh report")

    monkeypatch.setattr(
        pipeline,
        "PiRunner",
        lambda *, review: SimpleNamespace(run=generate_report, provider="test", model="test"),
    )
    status = pipeline.generate(run)
    assert status["state"] == "RENDERED"
    assert "report_url" not in status
    assert "image_url" not in status
    assert status["title"] == "Test"
    assert json.loads((run / "status.json").read_text())["title"] == "Test"
    assert status["download_reused_from"] is None
    assert status["transcript_reused_from"] == previous.name
    saved_input = json.loads((run / "input.json").read_text())
    assert saved_input.get("report_mode") == original_input.get("report_mode") == target_mode
    assert ("report_mode" in saved_input) == (target_mode is not None)
    assert saved_input["uploader"] == "UP"
    assert json.loads((run / "download/source.info.json").read_text()) == source_info
    assert not (run / "download/source.mp4").exists()
    assert (run / "report.html").read_text() == "fresh report"
    assert (run / "canonical-transcript.jsonl").stat().st_ino != (
        previous / "canonical-transcript.jsonl"
    ).stat().st_ino


@pytest.mark.parametrize("outcome", ["applied", "fallback"])
def test_style_runs_once_before_report_persistence_and_records_fallback(completed, monkeypatch,
                                                                      outcome):
    previous, _ = completed
    run = pipeline.create_run(previous.parent, URL)
    original = '<html><body><p data-source-units="unit-000001">原稿</p></body></html>'
    revised = original.replace('原稿', '修订稿')
    calls = []

    async def generate_report(current):
        calls.append("generation")
        (current / "report.html").write_text(original)

    def style(current, _runner):
        calls.append("style")
        assert (current / "report.html").read_text() == original
        directory = current / "style"
        directory.mkdir()
        (directory / "before.html").write_text(original)
        (directory / "changes.diff").write_text("fixture diff")
        result = {"status": outcome, **({"reason": "rejected"} if outcome == "fallback" else {})}
        (directory / "result.json").write_text(json.dumps(result))
        if outcome == "applied":
            (current / "report.html").write_text(revised)
        return result

    def render(current):
        calls.append("render")
        assert (current / "report.html").read_text() == (
            revised if outcome == "applied" else original)
        (current / "report.png").write_bytes(b"fixture")

    monkeypatch.setattr(pipeline, "PiRunner", lambda *, review: SimpleNamespace(
        run=generate_report, provider="fixture", model="fixture"))
    monkeypatch.setattr(pipeline, "edit_report", style)
    monkeypatch.setattr(pipeline, "render_report_image", render)
    result = pipeline.generate(run)
    assert result["state"] == "RENDERED"
    assert result["style_edit"]["status"] == outcome
    assert calls == ["generation", "style", "render"]
    from video_report_agent.storage import Store

    store = Store(previous.parent / "state.sqlite3", initialize=False)
    assert store.html(run.name) == (revised if outcome == "applied" else original)
    assert store.documents(run.name)["style/before.html"] == original
    trace = [json.loads(line) for line in (run / "run.trace.jsonl").read_text().splitlines()]
    end = next(e for e in trace if e["stage"] == "agent" and e["type"] == "stage_end")
    assert end["style_edit"]["status"] == outcome


@pytest.mark.parametrize("change", ["model", "mode", "ocr", "subtitle", "partial", "degraded"])
def test_incompatible_or_incomplete_text_is_not_reused(completed, change):
    previous, metadata = completed
    run = pipeline.create_run(previous.parent, URL)
    metadata = dict(metadata)
    if change == "model":
        metadata["asr_model"] = "other-model"
    elif change == "mode":
        metadata["transcript_mode"] = "fused"
    elif change == "ocr":
        metadata["ocr_mode"] = "auto"
    elif change == "subtitle":
        metadata["subtitle_file"] = "subtitle.srt"
    elif change == "partial":
        (previous / "canonical-transcript.jsonl").write_text("")
    else:
        path = previous / "transcript-manifest.json"
        manifest = json.loads(path.read_text())
        manifest["status"] = "DEGRADED"
        pipeline.write_json(path, manifest)
    assert reuse_transcript(run, metadata) is None
    download, _ = reuse_download(validate_bilibili_url(URL), run, request_subtitles=False)
    assert download is not None


def test_page_and_subtitle_download_requirements(completed):
    previous, _ = completed
    run = pipeline.create_run(previous.parent, URL + "?p=2")
    assert reuse_download(validate_bilibili_url(URL + "?p=2"), run, request_subtitles=False) == (
        None,
        None,
    )
    assert reuse_download(validate_bilibili_url(URL), run, request_subtitles=True) == (None, None)


@pytest.mark.parametrize("current,expected", [("", "缓存简介"), ("新简介", "新简介")])
def test_reused_transcript_preserves_available_description(completed, current, expected):
    previous, metadata = completed
    metadata["description"] = "缓存简介"
    pipeline.write_json(previous / "input.json", metadata)
    run = pipeline.create_run(previous.parent, URL)
    current_metadata = {**metadata, "description": current}
    assert reuse_transcript(run, current_metadata) == previous.name
    assert current_metadata["description"] == expected


def test_no_history_runs_normal_pipeline(tmp_path, monkeypatch):
    run = pipeline.create_run(tmp_path, URL)
    calls = []

    def download(*args, **kwargs):
        calls.append("download")
        raise RuntimeError("stop before external work")

    monkeypatch.setattr(pipeline, "download_bilibili_video", download)
    assert pipeline.generate(run)["state"] == "FAILED"
    assert calls == ["download"]


def test_failed_diagram_placeholder_does_not_block_pipeline_delivery(
    completed, tmp_path, monkeypatch,
):
    previous, metadata = completed
    for key in ("DIAGRAM_PROVIDER", "DIAGRAM_MODEL", "DIAGRAM_THINKING", "PI_API_KEY",
                "VIDEO_REPORT_SKILL_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PI_PROVIDER", "fixture")
    monkeypatch.setenv("PI_MODEL", "fixture")
    monkeypatch.setenv("PI_TASK_ISOLATION", "local")
    monkeypatch.setattr(pi_module, "PI_AGENT_DIR", tmp_path / "pi-config")
    run = pipeline.create_run(previous.parent, URL,
                              asr_backend=metadata["asr_backend"], asr_model=metadata["asr_model"])
    fake_pi = tmp_path / "pi"
    fake_pi.write_text(
        f'#!{sys.executable}\n'
        'import json, pathlib, sys\n'
        'json.loads(sys.stdin.readline())\n'
        'pathlib.Path("assets/diagram").mkdir(parents=True, exist_ok=True)\n'
        'pathlib.Path("assets/diagram/request.json").write_text("{}")\n'
        'pathlib.Path("report.html").write_text('
        '"<html><body>report<!-- video-report-diagram --></body></html>")\n'
        'print(json.dumps({"type":"message_end","message":{"role":"assistant","stopReason":"stop"}}))\n'
        'print(json.dumps({"type":"agent_settled"}), flush=True)\n'
    )
    fake_pi.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    status = pipeline.generate(run)
    assert status["state"] == "RENDERED", status
    assert "image_error" not in status
    assert "<body>report</body>" in (run / "report.html").read_text()
    assert (run / "report.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("visual_enabled", [False, True])
def test_completed_asr_is_reused_when_transcript_is_incomplete(
    completed, monkeypatch, visual_enabled
):
    previous, metadata = completed
    metadata.update(transcript_mode="fused", download_audio_only=False)
    pipeline.write_json(previous / "input.json", metadata)
    (previous / "canonical-transcript.jsonl").unlink()
    run = pipeline.create_run(previous.parent, URL, visual_enhancement=visual_enabled,
                              style_edit=False)
    calls = []

    def extract(media, output):
        assert media == run / "download/source.mp4"
        calls.append("audio")
        return SimpleNamespace(path=output, probe=SimpleNamespace(duration_ms=1000))

    def transcribe(*args, **kwargs):
        pytest.fail("completed ASR must be reused")

    def build(*args, **kwargs):
        calls.append("canonical")
        unit = SimpleNamespace(
            unit_id="unit-000001", start_ms=0, end_ms=1000, canonical_text="fresh text"
        )
        return built_fixture(run, unit)

    def sample(media, current, units):
        assert os.path.samefile(media, previous / "download/source.mp4")
        assert json.loads((current / "input.json").read_text())["download_audio_only"] is False
        (current / "visual").mkdir()
        calls.append("frames")
        return {"actual_frames": 1}

    def describe(current, **options):
        (current / "visual/observations.jsonl").write_text('{"frame_id":"frame-000001"}\n')
        calls.append("description")
        return {"request_seconds": 0.1}

    async def report(current):
        calls.append("report")
        assert "fresh text" in (current / "transcript.md").read_text()
        (current / "report.html").write_text("<html><body>fixture</body></html>")

    monkeypatch.setattr(pipeline, "extract_audio", extract)
    monkeypatch.setattr(pipeline, "transcribe_audio", transcribe)
    monkeypatch.setattr(pipeline, "build_transcript", build)
    monkeypatch.setattr(pipeline, "sample_frames", sample)
    monkeypatch.setattr(pipeline, "describe_frames", describe)
    monkeypatch.setattr(pipeline, "fetch_video", lambda *_: pytest.fail("video already cached"))
    monkeypatch.setattr(
        pipeline,
        "PiRunner",
        lambda *, review: SimpleNamespace(run=report, provider="test", model="test",
                                thinking="low", api_key="fixture-key"),
    )
    status = pipeline.generate(run)
    assert status["state"] == "RENDERED"
    assert status["download_reused_from"] == previous.name
    assert status["transcript_reused_from"] is None
    assert status["asr_reused_from"] == previous.name
    assert calls == ["audio", "canonical"] + (
        ["frames", "description"] if visual_enabled else []
    ) + ["report"]


def test_invalid_asr_is_not_reused(completed, monkeypatch):
    previous, _ = completed
    (previous / "canonical-transcript.jsonl").unlink()
    (previous / "asr.json").write_text("{}")
    run = pipeline.create_run(previous.parent, URL, style_edit=False)
    called = []

    def extract(media, output):
        return SimpleNamespace(path=output, probe=SimpleNamespace(duration_ms=1000))

    def transcribe(*args, **kwargs):
        called.append("asr")
        segment = {"ordinal": 0, "start_ms": 0, "end_ms": 1000, "text": "fresh text"}
        return SimpleNamespace(
            to_dict=lambda: {"segments": [segment]},
            segments=[segment],
        )

    def build(*args, **kwargs):
        unit = SimpleNamespace(
            unit_id="unit-000001", start_ms=0, end_ms=1000, canonical_text="fresh text"
        )
        return built_fixture(run, unit)

    async def report(current):
        (current / "report.html").write_text("<html><body>fixture</body></html>")

    monkeypatch.setattr(pipeline, "extract_audio", extract)
    monkeypatch.setattr(pipeline, "transcribe_audio", transcribe)
    monkeypatch.setattr(pipeline, "build_transcript", build)
    monkeypatch.setattr(
        pipeline,
        "PiRunner",
        lambda *, review: SimpleNamespace(run=report, provider="test", model="test",
                                thinking="low", api_key="fixture-key"),
    )
    assert pipeline.generate(run)["state"] == "RENDERED"
    assert called == ["asr"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("asr_backend", "paraformer"),
        ("asr_provider", "dashscope"),
        ("asr_parameters", {"changed": True}),
    ],
)
def test_backend_identity_prevents_reuse(completed, field, value):
    previous, metadata = completed
    run = pipeline.create_run(previous.parent, URL)
    assert reuse_transcript(run, {**metadata, field: value}) is None


def test_legacy_without_backend_not_reused(completed):
    previous, metadata = completed
    old = dict(metadata)
    del old["asr_backend"]
    pipeline.write_json(previous / "input.json", old)
    run = pipeline.create_run(previous.parent, URL)
    assert reuse_transcript(run, metadata) is None


def test_audio_download_reuse_does_not_supply_video_mode(completed):
    previous, metadata = completed
    (previous / "download/source.mp4").rename(previous / "download/source.m4a")
    metadata["download_audio_only"] = True
    pipeline.write_json(previous / "input.json", metadata)
    run = pipeline.create_run(previous.parent, URL)
    source = validate_bilibili_url(URL)
    assert reuse_download(source, run, request_subtitles=False) == (None, None)
    result, origin = reuse_download(source, run, request_subtitles=False, audio_only=True)
    assert origin == previous.name
    assert result.media_path.name == "source.m4a"


@pytest.mark.parametrize("ordinals", [[0, 0], [2, 1]])
def test_duplicate_or_reversed_asr_ordinals_are_not_reused(completed, ordinals):
    previous, metadata = completed
    pipeline.write_json(
        previous / "asr.json",
        {
            "segments": [
                {
                    "ordinal": ordinal,
                    "start_ms": i * 1000,
                    "end_ms": (i + 1) * 1000,
                    "text": "hello",
                    "words": [],
                }
                for i, ordinal in enumerate(ordinals)
            ]
        },
    )
    assert validated_asr(previous, metadata) is None


@pytest.mark.parametrize("enabled,pruned,audio_only", [
    (False, False, False), (True, False, False), (True, True, False), (True, False, True)
])
def test_visual_preparation_runs_after_transcript_reuse(
    completed, monkeypatch, enabled, pruned, audio_only
):
    previous, _ = completed
    if audio_only:
        metadata = json.loads((previous / "input.json").read_text())
        metadata["download_audio_only"] = True
        pipeline.write_json(previous / "input.json", metadata)
    if pruned:
        (previous / "download/source.mp4").unlink()
    selection = {"provider": "fixture", "model": "fixture", "thinking": "low"}
    run = pipeline.create_run(previous.parent, URL, visual_enhancement=enabled,
                              model_selection=selection, style_edit=False)
    calls = []

    def sample(video, current, units):
        assert current == run
        assert "hello" in (current / "transcript.md").read_text()
        assert units.is_file() and video.is_file()
        (current / "visual/frames").mkdir(parents=True)
        (current / "visual/frames/frame-000001.jpg").write_bytes(b"frame")
        pipeline.write_json(current / "visual/manifest.json", {"actual_frames": 1})
        calls.append("frames")
        return {"actual_frames": 1}

    def describe(current, **options):
        assert options == {**selection, "api_key": "fixture-key",
                           "agent_dir": pipeline.PI_AGENT_DIR}
        (current / "visual/observations.jsonl").write_text('{"frame_id":"frame-000001"}\n')
        calls.append("description")
        return {"request_seconds": 0.1}

    def download(source, current):
        assert pruned or audio_only
        (current / "download").mkdir(exist_ok=True)
        video = current / "download/visual.mp4"
        video.write_bytes(b"downloaded-video")
        calls.append("download")
        return video

    async def report(current):
        if enabled:
            assert (current / "visual/observations.jsonl").is_file()
        (current / "report.html").write_text("<html><body>report</body></html>")

    monkeypatch.setattr(pipeline, "sample_frames", sample)
    monkeypatch.setattr(pipeline, "describe_frames", describe)
    monkeypatch.setattr(pipeline, "fetch_video", download)
    def runner(**options):
        assert options == {**selection, "review": False}
        return SimpleNamespace(run=report, **selection, api_key="fixture-key")

    monkeypatch.setattr(pipeline, "PiRunner", runner)
    monkeypatch.setattr(pipeline, "render_report_image", lambda _: None)
    status = pipeline.generate(run)
    assert status["state"] == "RENDERED", status
    assert bool(status["transcript_reused_from"])
    expected = (["download"] if pruned or audio_only else []) + ["frames", "description"]
    if not enabled:
        expected = []
    assert calls == expected
    if enabled:
        from video_report_agent.storage import Store
        documents = Store(run.parent / "state.sqlite3").documents(run.name)
        assert "visual/observations.jsonl" in documents
        if audio_only:
            assert json.loads((run / "input.json").read_text())["download_audio_only"] is True
        if pruned:
            following = pipeline.create_run(run.parent, URL)
            media, _ = sql_reuse_download(
                validate_bilibili_url(URL), following, request_subtitles=False, audio_only=True
            )
            assert media is None, "Video-only visual input must never become an ASR media cache"


@pytest.mark.parametrize("bad", ['{"asr":{"segments":[]}}', '{}', 'broken', 'null'])
def test_invalid_ready_asr_is_reclaimed_before_transcription(completed, monkeypatch, bad):
    previous, metadata = completed
    (previous / "canonical-transcript.jsonl").unlink()
    run = pipeline.create_run(previous.parent, URL, transcript_only=True)
    store = import_fixtures(run.parent)
    key = pipeline.cache_key("asr", metadata)
    with store.transaction() as db:
        assert db.execute(
            "UPDATE cache_entries SET payload_json=? WHERE kind='asr' AND cache_key=?",
            (bad, key),
        ).rowcount == 1
    calls = []

    def transcribe(*args, **kwargs):
        row = store.cache("asr", key)
        calls.append((row["state"], row["producer_run"], row["execution_id"]))
        raw = [{"start": 0, "end": 1, "text": "fresh text"}]
        return AsrRun("test", DEFAULT_ASR_MODEL, "zh", 10,
                      normalize_asr_segments(raw).segments, {"segments": raw})

    monkeypatch.setattr(pipeline, "transcribe_audio", transcribe)
    monkeypatch.setattr(
        pipeline, "extract_audio",
        lambda media, output: SimpleNamespace(
            path=output, probe=SimpleNamespace(duration_ms=1000)
        ),
    )
    status = pipeline.generate(run)
    assert calls == [("PROCESSING", run.name, store.run(run.name)["execution_id"])]
    assert status["state"] == "TRANSCRIPT_READY"
    row = store.cache("asr", key)
    assert row["state"] == "READY"
    assert json.loads(row["payload_json"])["asr"]["segments"][0]["text"] == "fresh text"
    assert "fresh text" in store.documents(run.name)["transcript.md"]


@pytest.mark.parametrize("field", ["manifest", "artifacts"])
def test_import_skips_malformed_transcript_manifest(completed, field):
    previous, _ = completed
    manifest = previous / "transcript-manifest.json"
    data = json.loads(manifest.read_text())
    pipeline.write_json(manifest, [] if field == "manifest" else {**data, "artifacts": []})
    store = import_fixtures(previous.parent)
    with store.read() as db:
        assert db.execute("SELECT 1 FROM cache_entries WHERE kind='transcript'").fetchone() is None
        assert db.execute("SELECT 1 FROM cache_entries WHERE kind='asr'").fetchone()


def test_transcript_cache_excludes_per_run_documents_on_import_and_reuse(completed):
    previous, metadata = completed
    private = {
        "term-review.json": "{}",
        "source-context.json": "{}",
        "transcript.corrected.md": "old corrections",
    }
    for name, value in private.items():
        (previous / name).write_text(value)
    store = import_fixtures(previous.parent)
    key = pipeline.cache_key("transcript", metadata)
    payload = json.loads(store.cache("transcript", key)["payload_json"])
    assert private.items() <= store.documents(previous.name).items()
    assert private.keys().isdisjoint(payload["documents"])


def test_legacy_transcript_cache_never_exports_run_specific_documents(completed):
    previous, metadata = completed
    run = pipeline.create_run(previous.parent, URL)
    store = import_fixtures(run.parent)
    key = pipeline.cache_key("transcript", metadata)
    payload = json.loads(store.cache("transcript", key)["payload_json"])
    preparation = "source-preparation.json"
    store.document(run.name, preparation, "current")
    payload["documents"].update({
        preparation: "old",
        "term-review.json": "{}",
        "source-context.json": "{}",
        "transcript.corrected.md": "old corrections",
        "asr-task.json": "{}",
        "visual/observations.jsonl": "{}",
    })
    with store.transaction() as db:
        db.execute(
            "UPDATE cache_entries SET payload_json=? WHERE kind='transcript' AND cache_key=?",
            (json.dumps(payload), key),
        )
    assert sql_reuse_transcript(run, metadata) == previous.name
    documents = store.documents(run.name)
    assert documents[preparation] == "current"
    assert not (run / preparation).exists()
    for name in ("term-review.json", "source-context.json", "transcript.corrected.md",
                 "asr-task.json", "visual/observations.jsonl"):
        assert name not in documents and not (run / name).exists()
    assert "hello" in (run / "transcript.md").read_text()


@pytest.mark.parametrize("error", [FileNotFoundError(), OSError(errno.EXDEV, "cross-device link")])
def test_unlinkable_media_allows_fresh_download(completed, monkeypatch, error):
    previous, _ = completed
    run = pipeline.create_run(previous.parent, URL)
    source = validate_bilibili_url(URL)

    def fail_link(src, dst):
        raise error

    monkeypatch.setattr(os, "link", fail_link)
    assert reuse_download(source, run, request_subtitles=False) == (None, None)
    assert not (run / "download/source.mp4").exists()
    assert not (run / "download/source.info.json").exists()
