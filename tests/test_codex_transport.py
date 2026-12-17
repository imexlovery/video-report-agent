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


def tool_result(meta, *kinds):
    return {"content": [{"type": "text", "text": json.dumps(meta)}, *[{"type": x} for x in kinds]]}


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
        result=tool_result(
            {"source_ref": "sediment://id", "duration_seconds": 600, "has_audio": True}
        ),
    )
    video = dict(
        type="mcp_tool_call",
        server="codex_apps",
        status="completed",
        tool="video_understanding.video_view",
        arguments={"source_ref": "sediment://id"},
        result=tool_result(
            {"window_seconds": [0, 600], "audio_status": "present", "next_cursor": None},
            "image",
            "audio",
        ),
    )
    assert cli.parse(result(meta, video), "model", [path])["status"] == "completed"
    assert cli.parse(result(video), "model", [path])["status"] == "failed"
    assert cli.parse(result(meta, video), "model", [tmp_path / "other"])["status"] == "failed"
    assert cli.parse(result(meta, video), "model", [path, tmp_path / "other"])["status"] == "failed"
    assert cli.parse(result(meta, dict(video, arguments={})), "model", [path])["status"] == "failed"

    def page(
        cursor=None, after=None, end=600, modalities=("audio", "frames"), parts=("audio", "image")
    ):
        return dict(
            video,
            arguments={
                "source_ref": "sediment://id",
                "cursor": cursor,
                "modalities": list(modalities),
            },
            result=tool_result(
                {"window_seconds": [0, end], "audio_status": "present", "next_cursor": after},
                *parts,
            ),
        )

    first = page(after="continue")
    wrapped = dict(first, result=tool_result(first["result"]))
    last = page(cursor="continue", parts=("audio",))
    good = cli.parse(result(meta, wrapped, last), "model", [path])
    assert (
        good["status"] == "completed" and good["media_reads"] == 2 and good["verified_windows"] == 1
    )
    for calls in [
        [page(end=5)],
        [page(modalities=())],
        [page(modalities=("frames",))],
        [page(parts=("audio",))],
        [page(parts=("image",))],
        [first],
        [last],
        [first, page(cursor="wrong")],
        [first, page(cursor="continue", after="continue")],
        [dict(video, arguments={"source_ref": "sediment://other"})],
        [dict(video, result=tool_result({"isError": True, "content": []}))],
    ]:
        assert cli.parse(result(meta, *calls), "model", [path])["status"] == "failed"


def test_reconnect_requires_new_answer_and_an_unambiguous_terminal_event():
    reconnect = event("error", message="Reconnecting... 2/5")
    success = cli.parse(reconnect + "\n" + result(), "model", [])
    assert success["status"] == "completed" and success["reconnects"] == 1
    final = result().splitlines()
    for sequence in [
        [final[0], reconnect, final[1]],
        [event("error", message="terminal"), *final],
        [event("turn.failed"), reconnect, *final],
        [*final, reconnect],
        [*final, "{"],
    ]:
        assert cli.parse(sequence, "model", [])["status"] == "failed"


def test_interrupted_original_does_not_publish_or_discard_completed_reads(tmp_path):
    from video_report_agent.report_runtime.original import Original
    from video_report_agent.report_runtime.playback import Movie

    original = Original(Movie(tmp_path / "movie.mp4", 2, 320, 240), False)
    info = dict(audio=[[0, 2]], frames=[1], speed=1, width=1600, read_id=1)
    sent = {1: dict(arguments=dict(at=[1]), meta=info, kinds=["audio", "image"], seconds=1.1)}
    item = dict(
        type="mcp_tool_call",
        server="movie",
        tool="watch",
        arguments=dict(at=[1]),
        result=tool_result(info),
        status="completed",
    )
    partial = [event("item.completed", item=item), '{"type":']
    out = cli.parse(
        partial, "model", [], original=original, receipts=sent, interrupted="cli_timeout"
    )
    assert out["status"] == "failed" and out["failure"] == "cli_timeout" and out["usage"] is None
    assert out["video_reads"][0]["frames"] == [1]
