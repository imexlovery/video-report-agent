"""Exercise real extraction on synthetic Bilibili tracks without network access."""

import json
import subprocess
from types import SimpleNamespace

import pytest
from test_next_bridge import URL, source
from test_next_providers import install
from test_runtime import D

from video_report_agent import ingest, pipeline


@pytest.mark.parametrize("audio", ["aligned", "missing", "short", "images"])
def test_subtitle_hit_prepares_both_tracks_for_clip(tmp_path, monkeypatch, audio):
    def movie(path, track):
        path.parent.mkdir(exist_ok=True)
        args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:r=10:d=3"]
        if track != "missing":
            seconds = 1 if track == "short" else 3
            args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
        subprocess.run([*args, "-c:v", "mpeg4", path], check=True)
        return path

    def download(command, run_dir, runner):
        assert "bestaudio" not in command
        target = movie(run_dir / "download/source.mp4", audio)
        target.with_suffix(".info.json").write_text(json.dumps(
            dict(title="合成标题", uploader="示例", duration=3)))
        return SimpleNamespace(returncode=0, stderr="", stdout=str(target))

    monkeypatch.setattr(ingest, "_run_download", download)
    monkeypatch.setattr(pipeline, "fetch_video",
                        lambda _, run: movie(run / "download/visual.mp4", "missing"))
    monkeypatch.setenv("VREPORT_TASK_ISOLATION", "local")
    images = audio == "images"
    if images:
        monkeypatch.setenv("VREPORT_MODEL", "gpt-6.2-sol")
    action = dict(action="frames" if images else "clip", units=["unit-000001"])
    requests = install(monkeypatch, [json.dumps(action), D])
    run = pipeline.create_run(
        tmp_path, URL, runtime_name="next", visual_enhancement=True,
        evidence_mode="images" if images else "audio_video",
        transcript_mode="auto", prepared_source=source(),
    )
    result = pipeline.generate(run, render_image=False)
    if audio in {"missing", "short"}:
        assert result.get("error_code") == "VISUAL_ANALYSIS_FAILED", result
        assert not requests
        return
    assert result["state"] == "RENDERED", result
    assert len(requests) == 2
    assert (b"data:audio/mpeg;base64," in requests[1].content) is (not images)
    assert b"data:image/jpeg;base64," in requests[1].content
    assert "天青色" in (run / "report.html").read_text()
