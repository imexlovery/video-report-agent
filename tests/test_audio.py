import subprocess
from pathlib import Path

import pytest

from video_report_agent import audio


@pytest.mark.parametrize("prior", [False, True])
def test_ffmpeg_failure_does_not_create_final_audio(
    prior,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"not-a-real-video")
    output = tmp_path / "audio.wav"

    monkeypatch.setattr(audio.shutil, "which", lambda name: f"/fake/{name}")
    if prior:
        output.write_bytes(b"existing")

    def fail(command, **kwargs):
        Path(command[-1]).write_bytes(b"partial")
        return subprocess.CompletedProcess(args=command, returncode=9)

    monkeypatch.setattr(audio.subprocess, "run", fail)

    with pytest.raises(audio.AudioExtractionError, match="ffmpeg audio extraction failed"):
        audio.extract_audio(source, output)

    assert not (tmp_path / "audio.partial.wav").exists()
    if prior:
        assert output.read_bytes() == b"existing"
    else:
        assert not output.exists()
