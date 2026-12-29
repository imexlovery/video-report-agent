"""Explicit legacy import for old isolated file fixtures, before exercising SQL paths."""

from video_report_agent.migration import import_run
from video_report_agent.storage import Store
from video_report_agent.transcript_foundation import FUSION_VERSION, NORMALIZER_VERSION


def import_fixtures(root):
    store = Store(root / "state.sqlite3")
    for run in root.iterdir():
        if run.is_dir() and (run / "status.json").exists():
            import_run(store, run)
    return store


def asr_data(text):
    return {"segments": [
        {"ordinal": 0, "start_ms": 0, "end_ms": 1000, "text": text, "words": []},
    ]}


def manifest(video_id, *, full=False):
    artifacts = {"canonical_transcript": "canonical-transcript.jsonl"}
    if full:
        artifacts.update(source_text_events="source-text-events.jsonl",
                         transcript_manifest="transcript-manifest.json")
    return {
        "status": "READY",
        "video_id": video_id,
        "transcript_mode": "asr-only",
        "normalizer_version": NORMALIZER_VERSION,
        "fusion_version": FUSION_VERSION,
        "canonical_unit_count": 1,
        "artifacts": artifacts,
    }
