"""One interrupted video turn may be reissued, never the whole hosted job."""

import json

import httpx
import pytest
from next_fixtures import ASTRA
from test_next_original import DRAFT, USAGE, hosted_media

from video_report_agent.report_runtime import attempts, build_session, config
from video_report_agent.report_runtime.playback import Movie


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    video = tmp_path / "fixture.mp4"
    video.write_bytes(b"demo")
    monkeypatch.setattr(Movie, "open", lambda p: Movie(p, 600, 640, 360))
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    chosen = config.selection(ASTRA, "low", provider=config.RESPONSES)
    session = build_session(
        tmp_path / "next", chosen, native=True, strategy="agent", trace_root=tmp_path, max_calls=6
    )
    session.hosted = True
    paths, prompts = [], []

    class Cut(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created"}\n\n'
            yield b'data: {"type":"response.output_text.delta","delta":"private-partial"}\n\n'
            raise httpx.RemoteProtocolError("private-error")

    async def send(client, request, **kw):
        paths.append(request.url.path)
        if request.method == "DELETE":
            return httpx.Response(200, request=request, json=dict(id="file-video", deleted=True))
        if request.url.path == "/v1/files":
            if mode == "upload":
                raise httpx.RemoteProtocolError("upload")
            return httpx.Response(200, request=request, json=dict(id="file-video", bytes=4))
        assert request.url.path == "/v1/responses"
        payload = json.loads(request.content)
        assert payload["model"] == ASTRA and payload["store"] is False
        content = payload["input"][0]["content"]
        assert content[-1]["file_id"] == "file-video"
        prompts.append(content[0]["text"])
        turn = len(prompts)
        if turn == 4 or (turn == 5 and mode == "twice") or (turn == 2 and mode == "later"):
            if mode == "cancel":
                (tmp_path / "cancel.requested").touch()
            if mode == "short":
                monkeypatch.setattr(attempts, "time_left", lambda: 119)
            if mode == "headers":
                raise httpx.RemoteProtocolError("before headers")
            if mode == "reset":
                raise httpx.ReadError("reset")
            if mode in {"partial", "malformed"}:
                suffix = "" if mode == "partial" else "\n\n"
                body = 'data: {"type":"response.created"}\n\n'
                body += 'data: {"type":"response.output_text.delta"'
                return httpx.Response(200, request=request, text=body + suffix)
            if mode in {"error", "refused", "refusal_part", "refusal_item"}:
                event = {
                    "error": {"type": "error"},
                    "refused": {"type": "response.refusal.delta"},
                    "refusal_item": {
                        "type": "response.output_item.done",
                        "item": {"content": [{"type": "refusal"}]},
                    },
                    "refusal_part": {
                        "type": "response.content_part.added",
                        "part": {"type": "refusal"},
                    },
                }[mode]
                return httpx.Response(
                    200, request=request, text="data: " + json.dumps(event) + "\n\n"
                )
            if mode == "http":
                return httpx.Response(429, request=request, stream=Cut())
            if mode == "eof":
                return httpx.Response(200, request=request, text="data: [DONE]\n\n")
            return httpx.Response(
                200, request=request, stream=Cut(), headers={"x-request-id": "req_partial"}
            )
        call, result = hosted_media()
        call.update(start_seconds=0, end_seconds=600)
        if turn == 1:
            result["output"]["frames"] = [dict(timestamp_seconds=i * 60) for i in range(10)]
        else:
            result["output"]["frames"] = []
        answer = DRAFT
        if turn <= 3:
            answer = '{"action":"bookmark"}\n第' + str(turn) + "轮合成笔记"
        output = [
            call,
            result,
            dict(type="message", content=[dict(type="output_text", text=answer)]),
        ]
        data = dict(model=ASTRA, status="completed", output=output, usage=USAGE)
        event = dict(type="response.completed", response=data)
        if turn == 5:

            class Fragments(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b": keepalive\r"
                    yield b"\nda"
                    yield b"ta: " + json.dumps(event).encode()

            return httpx.Response(200, request=request, stream=Fragments())
        return httpx.Response(200, request=request, text="data: " + json.dumps(event) + "\n\n")

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    mode = None

    def run(case):
        nonlocal mode
        mode = case
        return session.run(None, video=video, original=True)

    return session, run, paths, prompts


@pytest.mark.parametrize("mode", ["headers", "body", "reset", "eof", "partial", "final"])
def test_resume_keeps_three_bookmarks_and_charges_one_slot(scenario, mode):
    s, run, paths, prompts = scenario
    if mode == "final":
        s.max_calls = 5
    run(mode)
    assert paths == ["/v1/files"] + ["/v1/responses"] * 5 + ["/v1/files/file-video"]
    assert [row["turn"] for row in s.stages] == [1, 2, 3, 5]
    assert [row["status"] for row in s.calls] == ["ok"] * 3 + ["failed", "ok"]
    assert len(s.original.reads) == 4 and s.original.upload["cleanup"] == "deleted"
    assert all(f"第{i}轮合成笔记" in prompts[-1] for i in (1, 2, 3))
    assert "private-partial" not in prompts[-1]
    assert f"含本轮还可回答 {s.max_calls - 4} 次" in prompts[-1]
    if mode == "final":
        assert "最后一轮" in prompts[-1] and '"action":"bookmark"' not in prompts[-1]
    assert "绿灯亮起" in (s.output / "report.html").read_text()
    receipt = (s.output / "receipt.json").read_text()
    trace = (s.trace_root / "model-attempts.jsonl").read_text()
    assert "private-" not in receipt + trace
    assert not json.loads(receipt)["priced"]
    failed, retry, end, task = list(map(json.loads, trace.splitlines()))[-4:]
    assert failed["pricing_status"] == "unknown" and not failed["usage"]
    assert retry["retry_of"] == 4 and retry["recovery_action"] == "retry_model"
    assert end["usage"]["totalTokens"] == 50 and task["success"]
    if mode == "body":
        stream = failed["response_stream"]
        assert failed["stream_interrupted"] == "RemoteProtocolError"
        assert stream["events_received"] == 2 and stream["bytes_received"] > 0
        assert stream["last_event"] == "response.output_text.delta"
        assert stream["request_id"] == "req_partial"


@pytest.mark.parametrize(
    "mode,count",
    [
        ("twice", 5),
        ("later", 4),
        ("short", 4),
        ("cancel", 4),
        ("budget", 4),
        ("error", 4),
        ("refused", 4),
        ("refusal_part", 4),
        ("refusal_item", 4),
        ("malformed", 4),
        ("http", 4),
        ("upload", 0),
        ("standalone", 4),
    ],
)
def test_resume_never_restarts_job_or_crosses_limits(scenario, mode, count):
    s, run, paths, prompts = scenario
    if mode == "budget":
        s.max_calls = 4
    if mode == "standalone":
        s.hosted = False
    expected = (
        json.JSONDecodeError
        if mode == "malformed"
        else (httpx.RemoteProtocolError, attempts.InterruptedCall)
    )
    with pytest.raises(expected):
        run(mode)
    assert len(prompts) == count and paths.count("/v1/files") == 1
    assert paths.count("/v1/files/file-video") == int(mode != "upload")
    assert sum("retry_of" in c for c in s.calls) == int(mode in {"twice", "later"})
    assert not (s.output / "report.html").exists()
