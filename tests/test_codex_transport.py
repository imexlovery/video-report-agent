import json
from types import SimpleNamespace

import pytest

from video_report_agent.report_runtime import codex as cli


def event(kind, **fields):
    return json.dumps(dict(type=kind, **fields))


def result(*items):
    events = [event("item.completed", item=item) for item in items]
    events += [
        event("item.completed", item=dict(type="agent_message", text="ok")),
        event(
            "turn.completed", usage=dict(input_tokens=15, cached_input_tokens=5, output_tokens=1)
        ),
    ]
    return "\n".join(events)


def test_cli_filtered_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "hidden")
    monkeypatch.setenv("CODEX_API_KEY", "hidden")
    monkeypatch.setenv("ADMIN_TOKEN", "hidden")
    monkeypatch.setenv("PI_API_KEY", "hidden")
    monkeypatch.setattr(cli.shutil, "which", lambda _: "/usr/bin/codex")

    def invoke(args, **kw):
        assert not any("hidden" in x for x in kw["env"].values())
        if args[1] == "login":
            return SimpleNamespace(returncode=0, stderr="Logged in using ChatGPT", stdout="")
        assert "--ephemeral" in args and "read-only" in args and "--ignore-user-config" in args
        assert 'forced_login_method="chatgpt"' in args
        assert "prompt" in kw["input"] and "prompt" not in args
        return SimpleNamespace(returncode=0, stdout=result())

    monkeypatch.setattr(cli.subprocess, "run", invoke)
    assert cli.codex("gpt-6.2-sol", "high", "prompt", [], 128)["subscription"]


def test_denies_key_login(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda _: "/usr/bin/codex")
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0, stdout="Logged in using an API key", stderr=""
        ),
    )
    with pytest.raises(ValueError, match="ChatGPT"):
        cli.login()


def test_invalid_tools_and_incomplete_media(tmp_path):
    assert cli.parse(result(dict(type="command_execution")), "model", [])["status"] == "failed"
    assert cli.parse(result(), "model", [{}])["status"] == "failed"
    assert (
        cli.parse(
            result(
                dict(
                    type="mcp_tool_call",
                    tool="other.video_view",
                    server="other",
                    status="completed",
                )
            ),
            "model",
            [{}],
        )["status"]
        == "failed"
    )
    path = tmp_path / "clip.mp4"
    meta = dict(
        type="mcp_tool_call",
        server="codex_apps",
        status="completed",
        tool="video_understanding.get_metadata",
        arguments={"path": str(path)},
    )
    video = dict(
        type="mcp_tool_call",
        server="codex_apps",
        status="completed",
        tool="video_understanding.video_view",
        arguments={"source_ref": "sediment://id"},
    )
    assert cli.parse(result(meta, video), "model", [path])["status"] == "completed"
    assert cli.parse(result(video), "model", [path])["status"] == "failed"
    assert cli.parse(result(meta, video), "model", [tmp_path / "other"])["status"] == "failed"
    assert cli.parse(result(meta, video), "model", [path, tmp_path / "other"])["status"] == "failed"
    assert cli.parse(result(meta, dict(video, arguments={})), "model", [path])["status"] == "failed"
