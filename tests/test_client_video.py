"""Offline Responses protocol and writer tests. No remote Files, credential or model."""

import base64
import json
import shutil
import subprocess

import httpx
import pytest
from next_fixtures import ASTRA

from video_report_agent.failures import RequestDeadline
from video_report_agent.report_runtime import attempts, build_session, config, playback
from video_report_agent.report_runtime.bridge import original_access, require_original
from video_report_agent.report_runtime.client_video import ClientTurn, Rejected, _plan

DRAFT = '<h1>试车</h1>\n<p data-source-units="5">绿灯亮起。</p>'
PRIVATE = "never-write-this"
USAGE = dict(input_tokens=40, output_tokens=10)


def call(key="clip", **fields):
    return (
        dict(
            type="video_read_call",
            status="completed",
            execution="client",
            id="vrc_" + key,
            call_id=key,
            video_id="source",
            start_seconds=5,
            end_seconds=7,
            modalities=["audio", "frames"],
            frames=dict(fps=1, size=dict(width=320, height=180)),
            compression=0.05,
        )
        | fields
    )


def answer(text=DRAFT):
    return dict(type="message", content=[dict(type="output_text", text=text)])


def stub(monkeypatch, steps):
    seen = []

    async def send(client, request, **kw):
        assert request.url.path == "/v1/responses" and request.method == "POST"
        payload = json.loads(request.content)
        seen.append(payload)
        assert payload["store"] is False and "previous_response_id" not in payload
        if "tools" not in payload:
            assert len(payload["input"][0]["content"]) == 1
            assert "预算末尾的笔记" in payload["input"][0]["content"][0]["text"]
            data = dict(model=ASTRA, usage=USAGE, status="completed", output=[answer()])
            body = json.dumps(dict(type="response.completed", response=data))
            return httpx.Response(200, request=request, text=f"data: {body}\n\n")
        assert payload["tools"] == [dict(type="video_read", execution="client")]
        assert payload["include"] == ["reasoning.encrypted_content"]
        first = payload["input"][0]["content"]
        assert first[0] == dict(type="input_video_reference", execution="client", video_id="source")
        output = steps[len(seen) - 1]
        if isinstance(output, Exception):
            raise output
        if output == "cut":
            return httpx.Response(
                200, request=request, text='data: {"type":"response.created"}\n\n'
            )
        data = dict(model=ASTRA, usage=USAGE, status="completed", output=output)
        body = json.dumps(dict(type="response.completed", response=data))
        return httpx.Response(200, request=request, text=f"data: {body}\n\n")

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return seen


def session(tmp_path, monkeypatch, calls=6):
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    chosen = config.selection(ASTRA, "low", provider=config.RESPONSES)
    s = build_session(
        tmp_path / "next",
        chosen,
        native=True,
        client_video=True,
        video_transport='http',
        strategy="agent",
        max_calls=calls,
        trace_root=tmp_path,
    )
    s.hosted = True
    return s


@pytest.fixture
def job(tmp_path, monkeypatch):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"local fixture")
    movie = playback.Movie(video, 100, 640, 360, 25)
    monkeypatch.setattr(playback.Movie, "open", lambda _: movie)
    monkeypatch.setattr(playback, "frame", lambda path, t, width, **kw: (t, b"frame"))
    monkeypatch.setattr(playback, "sound", lambda *a, **kw: b"sound")
    s = session(tmp_path, monkeypatch)
    return s, lambda: s.run(None, video=video, original=True)


def test_client_video_guidance_uses_the_existing_bookmark(job, monkeypatch):
    s, run = job
    note = '{"action":"bookmark","guides":["逐项"]}\n5 绿灯亮起'
    seen = stub(monkeypatch, [[call()], [answer(note)], [call("next")], [answer()]])
    run()
    first, resumed = [seen[i]["input"][0]["content"][1]["text"] for i in (0, 2)]
    assert '"guides"' in first and "共用题干" not in first
    assert "共用题干" in resumed and "测试配置" not in resumed
    assert s.turns_used == 2 and len(seen) == 4


def test_client_protocol_replay_and_resume(job, monkeypatch):
    s, run = job
    note = '{"action":"bookmark"}\n5 绿灯亮起'
    meta = call("meta", type="video_metadata_call")
    for key in ("frames", "compression", "modalities", "start_seconds", "end_seconds", "status"):
        meta.pop(key)
    reason = dict(type="reasoning", encrypted_content=PRIVATE, summary=[])
    seen = stub(
        monkeypatch,
        [
            [meta],
            [reason, call()],
            "cut",
            [answer(note)],
            [call("review", start_seconds=3)],
            [answer()],
        ],
    )
    run()
    assert [r["tool_choice"] for r in seen] == [
        "required",
        "auto",
        "auto",
        "auto",
        "required",
        "auto",
    ]
    assert seen[2] == seen[3]
    assert seen[1]["input"][-1] == dict(
        type="video_metadata_call_output",
        execution="client",
        call_id="meta",
        output=dict(duration_seconds=100, width=640, height=360, source_fps=25, has_audio=True),
    )
    assert seen[2]["input"][-3:-1] == [reason, call()]
    media = seen[2]["input"][-1]["output"]
    assert [r["timestamp_seconds"] for r in media["frames"]] == [5, 6]
    assert media["audio"]["audio_url"].startswith("data:audio/mp4;base64,")
    assert len(seen[4]["input"]) == 1 and "5 绿灯亮起" in seen[4]["input"][0]["content"][1]["text"]
    assert len(s.calls) == 6 and s.turns_used == 2 and s.calls[3]["retry_of"] == 3
    receipt = json.loads((s.output / "receipt.json").read_text())
    assert receipt["playback"]["audio_seconds"] == 4 and receipt["playback"]["replay_seconds"] == 2
    assert receipt["video_budget"]["extra_remaining"] == 14
    assert len(receipt["playback"]["reads"]) == 2 and "upload" not in receipt["playback"]
    assert receipt["priced"] is False and s.calls[2]["pricing_status"] == "unknown"
    trace = (s.trace_root / "model-attempts.jsonl").read_text()
    events = list(map(json.loads, trace.splitlines()))
    assert len([r for r in events if r["kind"] == "request_finished"]) == 6
    assert events[-1]["success"] and "client_video" in trace
    for log in [trace, json.dumps(receipt), (s.trace_root / "run.trace.jsonl").read_text()]:
        assert all(x not in log for x in (PRIVATE, "base64,", "test-only", "vrc_clip"))
    assert "绿灯亮起" in (s.output / "report.html").read_text()


@pytest.mark.parametrize(
    "mode", ["timeout", "twice", "cancel", "refusal", "bad_identifier", "duplicate"]
)
def test_unacknowledged_media_not_evidence(job, monkeypatch, mode):
    s, run = job
    failure = {
        "timeout": [httpx.ReadTimeout("fixture")],
        "twice": ["cut", "cut"],
        "cancel": ["cut"],
        "refusal": [[dict(type="message", content=[dict(type="refusal")])]],
        "bad_identifier": [[call(video_id="../../foreign")]],
        "duplicate": [[call()]],
    }[mode]
    seen = stub(monkeypatch, [[call()], *failure])
    if mode == "cancel":
        monkeypatch.setattr(s, "cancelled", lambda: len(seen) >= 2)
    with pytest.raises(RequestDeadline if mode == "timeout" else ValueError):
        run()
    assert not s.original.reads and not (s.output / "report.html").exists()
    assert len(seen) == len(failure) + 1
    if mode == "timeout":
        assert s.calls[-1]["timeout_phase"] == "responses"


def test_call_budget_counts_rejections_and_closes_tool_loop(job, monkeypatch):
    s, run = job
    s.max_calls = 1
    seen = stub(
        monkeypatch,
        [
            [call("bad", frames=dict(fps=100))],
            [call()],
            [call("more", start_seconds=4)],
            [answer()],
        ],
    )
    run()
    assert isinstance(seen[1]["input"][-1]["output"], str)
    assert seen[-1]["tool_choice"] == "none" and len(seen) == 4
    assert len(s.original.reads) == 2 and s.turns_used == 1 and s.video_extras_left == 0
    assert s.calls[0]["client_video"]["tools"][0]["status"] == "rejected"


def test_batch_and_budget_guard(job, monkeypatch):
    s, run = job
    seen = stub(monkeypatch, [[call("a"), call("b", start_seconds=4)], [answer()]])
    run()
    assert [r["call_id"] for r in seen[-1]["input"][1:]] == ["a", "b", "a", "b"]
    turn = ClientTurn(s, "turn-test", "prompt")
    turn.player.remaining = 1
    with pytest.raises(Rejected, match="Context"):
        turn._read(call("other"))
    turn.frames = 64
    with pytest.raises(Rejected, match="Context"):
        turn._read(call("other", modalities=["frames"]))
    monkeypatch.setattr(attempts, "time_left", lambda: 119)
    with pytest.raises(RequestDeadline):
        turn._read(call())


@pytest.mark.parametrize(
    "change",
    [
        dict(start_seconds=-1),
        dict(start_seconds=float("nan")),
        dict(end_seconds=600),
        dict(frames={"fps": 90}),
        dict(frames={"fps": 1, "crop": dict(x=0, y=0, width=2000, height=10)}),
        dict(frames={"fps": 1, "size": dict(width="1,scale", height=1)}),
        dict(frames={"fps": 1, "size": dict(width=2000, height=1)}),
        dict(modalities=["other"]),
        dict(modalities=["frames"], frames=None),
    ],
)
def test_plan_rejects_oversize_or_invalid_requests(change, tmp_path):
    movie = playback.Movie(tmp_path / "unused.mp4", 2365, 1920, 1080, 25)
    with pytest.raises(Rejected):
        _plan(call(**change), movie)


def test_client_route_freezes_consent(monkeypatch):
    model = dict(model=ASTRA, provider=config.RESPONSES)
    opts = dict(
        public=True, original_consent="playback", video_execution="client", strategy="agent"
    )
    monkeypatch.setenv("VREPORT_VIDEO_EXECUTION", "client")
    assert original_access(config.RESPONSES) == "playback"
    monkeypatch.setenv("VREPORT_VIDEO_EXECUTION", "server")
    require_original(model, opts)
    for override in [
        dict(original_consent="upload"),
        dict(video_execution="server"),
        dict(video_execution="other"),
    ]:
        with pytest.raises(ValueError):
            require_original(model, opts | override)


def make_video(video, seconds):
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=640x360:r=25",
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=44100",
            "-t",
            str(seconds),
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            video,
        ],
        check=True,
    )


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_real_client_crop_audio_and_exclusive_end(tmp_path, monkeypatch):
    video = tmp_path / "movie.mp4"
    make_video(video, 8)
    s = session(tmp_path, monkeypatch)
    spec = call(
        frames=dict(
            fps=2, crop=dict(x=40, y=30, width=400, height=200), size=dict(width=160, height=80)
        )
    )
    caption = '<p class="still" data-source-units="5">局部测试画面。</p>'
    seen = stub(monkeypatch, [[spec], [answer(DRAFT + caption)]])
    s.run(None, video=video, original=True, stills=True)
    assert s.original.illustrated == [dict(status="caption_only")]
    data = seen[-1]["input"][-1]["output"]
    assert [f["timestamp_seconds"] for f in data["frames"]] == pytest.approx([5, 5.52, 6, 6.52])
    for uri in [data["frames"][0]["image_url"], data["audio"]["audio_url"]]:
        contents = base64.b64decode(uri.split(",")[1])
        result = json.loads(
            subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", "pipe:0"], input=contents
            )
        )
        stream = result["streams"][0]
        if uri.startswith("data:image"):
            assert (stream["width"], stream["height"]) == (160, 80)
        else:
            assert stream["codec_name"] == "aac" and float(stream["duration"]) == pytest.approx(
                2, abs=0.1
            )


def test_rejected_media_does_not_consume_history(job, monkeypatch):
    s, run = job
    stub(monkeypatch, [[call()], [answer()]])
    run()
    turn = ClientTurn(s, "test", "prompt")
    turn.player.byte_limit = 25
    turn._read(call())
    before = (turn.player.sent, turn.player.remaining, turn.player.seen.copy(), turn.frames)
    with pytest.raises(ValueError, match="材料过大"):
        turn._read(call("new", start_seconds=4))
    assert before == (turn.player.sent, turn.player.remaining, turn.player.seen, turn.frames)


def test_last_bookmark_can_use_reserved_writing_turn(job, monkeypatch):
    s, run = job
    s.max_calls = 2
    steps = [[call(str(i), start_seconds=i)] for i in range(6)]
    steps.append([answer('{"action":"bookmark"}\n5 预算末尾的笔记')])
    seen = stub(monkeypatch, steps)
    run()
    assert len(seen) == 8 and s.turns_used == 2 and not s.video_extras_left
    assert seen[-2]["tool_choice"] == "none" and "tools" not in seen[-1]
    assert (s.output / "report.html").exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_display_coordinates_follow_rotation(tmp_path):
    source, rotated = tmp_path / "src.mp4", tmp_path / "portrait.mp4"
    make_video(source, 1)
    help_text = subprocess.check_output(["ffmpeg", "-hide_banner", "-h", "full"])
    options = (
        ["-display_rotation", "90", "-i", source]
        if b"-display_rotation" in help_text
        else ["-i", source, "-metadata:s:v:0", "rotate=90"]
    )
    subprocess.run(["ffmpeg", "-v", "error", *options, "-c", "copy", rotated], check=True)
    movie = playback.Movie.open(rotated)
    assert movie.display_size == (360, 640)
    spec = call(
        start_seconds=0,
        end_seconds=1,
        modalities=["frames"],
        frames=dict(fps=1, crop=dict(x=0, y=400, width=160, height=120)),
    )
    args, transform, _ = _plan(spec, movie)
    result = playback.Player(movie).watch(args, client=True, transform=transform)
    assert result["content"][-1]["mimeType"] == "image/jpeg"


@pytest.mark.parametrize("duration", [360, 420, 600, 720, 2365, 6000])
def test_suggested_overview_avoids_empty_tail_sample(tmp_path, duration):
    import re

    from video_report_agent.report_runtime.original import Original

    movie = playback.Movie(tmp_path / "fixture.mp4", duration, 1920, 1080, 25)
    prompt = Original(movie, True, client=True).sampling_instruction()
    fps = float(re.search(r"fps=([0-9.]+)", prompt)[1])
    args, _, _ = _plan(
        call(
            start_seconds=0,
            end_seconds=duration,
            modalities=["frames"],
            frames=dict(fps=fps, size=dict(width=320, height=180)),
        ),
        movie,
    )
    assert len(args["at"]) == 10 and args["at"][-1] < duration - 1 / 25


@pytest.mark.parametrize("count", [9, 11, 12])
def test_batch_over_limit_truncates_and_continues_to_submit(job, monkeypatch, count):
    from video_report_agent.report_runtime.client_video import MAX_BATCH

    s, run = job
    batch = [
        call(
            f"f{i}",
            start_seconds=i * 5,
            end_seconds=i * 5 + 1,
            modalities=["frames"],
            frames=dict(fps=1, size=dict(width=320, height=180)),
        )
        for i in range(count)
    ]
    audio = [call("aud", start_seconds=5, end_seconds=7, modalities=["audio"])]
    seen = stub(monkeypatch, [batch, audio, [answer()]])
    run()
    assert (s.output / "report.html").exists()
    replies = [item for item in seen[1]["input"] if item.get("type") == "video_read_call_output"]
    assert [r["call_id"] for r in replies] == [f"f{i}" for i in range(count)]
    assert all(
        isinstance(r["output"], dict) and r["output"].get("frames") for r in replies[:MAX_BATCH]
    )
    assert all(
        isinstance(r["output"], str) and str(MAX_BATCH) in r["output"]
        for r in replies[MAX_BATCH:]
    )
    tools = s.calls[0]["client_video"]["tools"]
    assert [t["status"] for t in tools[:MAX_BATCH]] == ["ok"] * MAX_BATCH
    assert [t["status"] for t in tools[MAX_BATCH:]] == ["rejected"] * (count - MAX_BATCH)
    assert all(t.get("error_kind") == "batch_limit" for t in tools[MAX_BATCH:])
    assert s.calls[0]["status"] == "ok"


def test_batch_overflow_still_rejects_invalid_identifier(job, monkeypatch):
    from video_report_agent.report_runtime.client_video import MAX_BATCH

    s, run = job
    batch = [
        call(
            f"f{i}",
            start_seconds=i * 5,
            end_seconds=i * 5 + 1,
            modalities=["frames"],
            frames=dict(fps=1, size=dict(width=320, height=180)),
            **({"video_id": "../../foreign"} if i == MAX_BATCH else {}),
        )
        for i in range(MAX_BATCH + 1)
    ]
    stub(monkeypatch, [batch])
    with pytest.raises(ValueError, match="无效客户端读片响应"):
        run()
    assert s.calls[0]["failure_category"] == "video_protocol_error"
    assert not s.original.reads


@pytest.mark.parametrize("mode", ["with_text", "empty_recover", "empty_repeat", "no_budget"])
def test_closed_turn_tolerates_stray_tool_calls(job, monkeypatch, mode):
    s, run = job
    if mode == "no_budget":
        s.max_calls = 1
        steps = [
            [call(f"s{i}", start_seconds=i)] for i in range(3)
        ] + [[call("stray", start_seconds=10)]]
        seen = stub(monkeypatch, steps)
        with pytest.raises(ValueError, match="未正常成稿"):
            run()
        assert s.calls[-1].get("failure_category") != "video_protocol_error"
        assert s.calls[-1]["client_video"]["tools"][0]["status"] == "rejected"
        assert len(seen) == 4
        return
    if mode == "with_text":
        steps = [[call(f"s{i}", start_seconds=i)] for i in range(6)]
        steps.append([call("stray", start_seconds=10), answer()])
        seen = stub(monkeypatch, steps)
        run()
        assert (s.output / "report.html").exists()
        assert len(seen) == 7
        assert s.calls[-1]["client_video"]["tools"][0]["status"] == "rejected"
        assert s.calls[-1]["client_video"]["tools"][0]["error_kind"] == "turn_closed"
        return
    if mode == "empty_recover":
        steps = [[call(f"s{i}", start_seconds=i)] for i in range(6)]
        steps.extend([[call("stray", start_seconds=10)], [answer()]])
        seen = stub(monkeypatch, steps)
        run()
        assert (s.output / "report.html").exists()
        assert len(seen) == 8 and seen[-1]["tool_choice"] == "none"
        stray_reply = seen[-1]["input"][-2]
        assert stray_reply["type"] == "video_read_call_output"
        assert stray_reply["call_id"] == "stray"
        assert isinstance(stray_reply["output"], str)
        assert s.calls[-2]["client_video"]["tools"][0]["error_kind"] == "turn_closed"
        return
    steps = [[call(f"s{i}", start_seconds=i)] for i in range(6)]
    steps.extend([[call("stray1", start_seconds=10)], [call("stray2", start_seconds=11)]])
    seen = stub(monkeypatch, steps)
    with pytest.raises(ValueError, match="未正常成稿"):
        run()
    assert len(seen) == 8
    assert all(c.get("failure_category") != "video_protocol_error" for c in s.calls)


def test_client_prompt_declares_max_batch(tmp_path):
    from video_report_agent.report_runtime.client_video import MAX_BATCH
    from video_report_agent.report_runtime.original import Original

    movie = playback.Movie(tmp_path / "fixture.mp4", 600, 1920, 1080, 25)
    prompt = Original(movie, True, client=True).instructions(True)
    assert f"最多并行 {MAX_BATCH} 个工具调用" in prompt


@pytest.mark.parametrize(
    "exc,kind,fragment",
    [
        (subprocess.TimeoutExpired("ffmpeg", 60), "decode_timeout", "timed out"),
        (ValueError("材料过大，请缩小本次音画范围"), "media_size_limit", "byte limit"),
        (ValueError("片尾已没有画面，请向前选取"), "frame_unavailable", "timestamp unavailable"),
        (
            ValueError("该时间点没有可解码画面，请选邻近的时刻"),
            "frame_unavailable",
            "timestamp unavailable",
        ),
        (ValueError("画面时间无法对齐"), "frame_unavailable", "timestamp unavailable"),
        (Rejected("Bad interval."), "rejected", "Bad interval."),
        (ValueError("未能读全指定音轨，请缩小范围重试"), "audio_decode_error", "Audio clip"),
        (subprocess.CalledProcessError(1, "ffmpeg"), "decode_error", "FFmpeg failed"),
        (OSError("disk error"), "io_error", "I/O error"),
    ],
)
def test_fulfill_distinguishes_media_failure_kinds(job, monkeypatch, exc, kind, fragment):
    s, _ = job
    movie = playback.Movie(s.trace_root / "source.mp4", 100, 640, 360, 25)
    s.original = type("Orig", (), {"movie": movie})()
    turn = ClientTurn(s, "turn-1", "prompt")

    def boom(*a, **kw):
        raise exc

    monkeypatch.setattr(turn.player, "watch", boom)
    record = dict(name="turn-1", client_video=dict(tools=[]))
    reply = turn._fulfill(call("x"), record)
    assert fragment in reply["output"]
    tool = record["client_video"]["tools"][0]
    assert tool["status"] == "rejected" and tool["error_kind"] == kind
    events = [
        json.loads(line) for line in (s.trace_root / "run.trace.jsonl").read_text().splitlines()
    ]
    end = next(e for e in events if e.get("stage") == "video_read" and e.get("type") == "stage_end")
    assert end["error_kind"] == kind
