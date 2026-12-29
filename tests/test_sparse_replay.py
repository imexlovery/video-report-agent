"""Offline frozen-command checks; a subprocess stub fails before any actual invocation."""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

path = Path(__file__).parents[1] / "evals/sparse-visual/compare_reports.py"
spec = importlib.util.spec_from_file_location("compare_reports", path)
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)


@pytest.mark.parametrize("explicit_key", [False, True])
def test_replay_does_not_send_placeholder_or_lose_extensions(tmp_path, monkeypatch, explicit_key):
    import os

    baseline = tmp_path / "base"
    baseline.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    out = tmp_path / "out"
    for name in (
        "transcript.md",
        "SKILL.md",
        "request_trace.ts",
        "report_diagram.ts",
        "diagram.md",
    ):
        (baseline / name).write_text(name)
    (baseline / "input.json").write_text(
        '{"model_selection":{"provider":"offline","model":"mock"}}'
    )
    command = ["pi", "--extension", str(baseline / "report_diagram.ts")]
    if explicit_key:
        command.extend(["--api-key", "[redacted]"])
    (baseline / "invocation.json").write_text(
        json.dumps(dict(cwd=str(baseline), command=command, prompt="test"))
    )
    monkeypatch.setattr(os, "environ", {"PATH": os.environ["PATH"]})

    async def failed_start(*cmd, **kwargs):
        assert "--api-key" not in cmd
        assert (out / "report_diagram.ts").read_text() == "report_diagram.ts"
        assert (out / "diagram.md").read_text() == "diagram.md"
        raise OSError("unavailable")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", failed_start)
    args = SimpleNamespace(baseline=baseline, config=config, observations=None, output=out)
    with pytest.raises(ValueError if explicit_key else OSError):
        asyncio.run(replay.generate(args))
    assert json.loads((out / "run-status.json").read_text())["status"] == "failed"
