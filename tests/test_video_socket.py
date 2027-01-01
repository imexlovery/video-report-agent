"""Local WebSocket protocol tests, without provider or credential access."""

import json
import threading
from contextlib import contextmanager

import pytest
from next_fixtures import ASTRA
from test_client_video import DRAFT, USAGE, answer, call, session
from websockets.sync.server import serve

from video_report_agent.failures import RequestDeadline
from video_report_agent.report_runtime import api, playback, video_socket


@contextmanager
def socket_server(monkeypatch, handle):
    monkeypatch.setattr(video_socket, "_proxy", lambda: None)
    with serve(handle, "127.0.0.1", 0, ping_interval=None) as server:
        address = f"ws://127.0.0.1:{server.socket.getsockname()[1]}"
        monkeypatch.setattr(video_socket,"socket_url",lambda:address)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(3)


@pytest.fixture
def job(tmp_path, monkeypatch):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"fixture")
    monkeypatch.setattr(playback.Movie, "open", lambda _: playback.Movie(video, 260, 640, 360, 25))
    monkeypatch.setattr(playback, "frame", lambda path, t, width, **kw: (t, b"frame"))
    decoded = []

    def sound(path, a, length, *args, **kw):
        decoded.append((a, length))
        return b"fixture"

    monkeypatch.setattr(playback, "sound", sound)
    s = session(tmp_path, monkeypatch)
    s.video_transport = "websocket"
    return s, lambda: s.run(None, video=video, original=True), decoded


def complete(ws, number, output):
    response = dict(
        id=f"resp_{number}", status="completed", model=ASTRA, usage=USAGE, output=output
    )
    ws.send(json.dumps(dict(type="response.completed", response=response)))


@pytest.mark.parametrize("mode", ["normal", "reset", "cache_lost", "twice", "refused", "oversize"])
def test_incremental_context_with_bounded_recovery(job, monkeypatch, mode):
    s, run, decoded = job
    requests = []
    upgraded = []

    def handle(ws):
        upgraded.append(ws.request.headers["X-Client-Request-Id"])
        for raw in ws:
            req = json.loads(raw)
            requests.append(req)
            i = len(requests)
            if i == 1:
                complete(
                    ws, i, [dict(type="reasoning", encrypted_content="private-reasoning"), call()]
                )
            elif i == 2 and mode in ("cache_lost", "refused"):
                code = (
                    "previous_response_not_found"
                    if mode == "cache_lost"
                    else "invalid_request_error"
                )
                ws.send(json.dumps(dict(type="error", error=dict(code=code, message="private"))))
            elif (i == 2 and mode == "reset") or mode in ("twice", "oversize"):
                ws.close(1009 if mode == "oversize" else 1011, "private")
                return
            else:
                complete(ws, i, [answer(DRAFT)])

    with socket_server(monkeypatch, handle):
        if mode in ("twice", "refused", "oversize"):
            with pytest.raises(ValueError):
                run()
            assert not s.original.reads and not (s.output / "report.html").exists()
        else:
            run()
            assert s.original.summary()["audio_seconds"] == 2
            assert (s.output / "report.html").exists()
    assert decoded == [(5, 2)]
    assert all(
        r["type"] == "response.create" and not r["store"] and "stream" not in r for r in requests
    )
    assert "previous_response_id" not in requests[0]
    assert requests[1]["previous_response_id"] == "resp_1"
    assert len(requests[1]["input"]) == 1
    assert requests[1]["input"][0]["type"] == "video_read_call_output"
    if mode in ("reset", "cache_lost", "twice"):
        assert len(requests) == 3 and len(set(upgraded)) == 2
        assert s.calls[-1]["retry_of"] == 2
        assert "previous_response_id" not in requests[2]
        assert requests[2]["input"][-1] == requests[1]["input"][0]
        assert requests[2]["input"][1]["encrypted_content"] == "private-reasoning"
    else:
        assert len(requests) == 2 and len(upgraded) == 1
    trace = (s.trace_root / "run.trace.jsonl").read_text()
    stages = [row for row in map(json.loads, trace.splitlines()) if row["stage"] == "video_read"]
    assert [x["type"] for x in stages] == ["stage_start", "stage_end"]
    receipt = (s.output / "receipt.json").read_text()
    assert all(k not in receipt + trace for k in ("base64,", "private", "test-only"))
    assert s.calls[1]["response_stream"]["incremental"]
    assert s.calls[1]["response_stream"]["request_bytes"] > 0


def test_socket_deadline_even_with_pongs(job, monkeypatch):
    s, run, decoded = job
    monkeypatch.setattr(api, "request_timeout", lambda *a, **kw: 0.3)
    monkeypatch.setattr(video_socket, "PING_INTERVAL", 0.04)

    def handle(ws):
        ws.recv()
        ws.wait_closed(2)

    with socket_server(monkeypatch, handle), pytest.raises(RequestDeadline):
        run()
    assert len(s.calls) == 1 and not decoded
    assert s.calls[0]["timeout_phase"] == "responses"
    assert s.calls[0]["response_stream"]["phase"] == "waiting_event"


def test_single_and_batch_limits(job, monkeypatch):
    s, run, decoded = job
    requests = []

    def handle(ws):
        for raw in ws:
            requests.append(json.loads(raw))
            i = len(requests)
            if i == 1:
                complete(ws, i, [call("large", start_seconds=0, end_seconds=540)])
            elif i == 2:
                complete(
                    ws,
                    i,
                    [
                        call("aa", end_seconds=205, frames={"fps": 0.04}),
                        call("bb", start_seconds=205, end_seconds=246, modalities=["audio"]),
                    ],
                )
            else:
                complete(ws, i, [answer()])

    with socket_server(monkeypatch, handle):
        run()
    assert decoded == [(5, 200)]
    assert "240 seconds" in requests[1]["input"][0]["output"]
    assert "240 seconds" in requests[2]["input"][1]["output"]
    assert s.original.summary()["audio_seconds"] == 200
    assert len(s.original.reads) == 1


def test_socket_rejects_handshake_failure(job, monkeypatch):
    s, run, _ = job
    with serve(
        lambda ws: None, "127.0.0.1", 0, process_request=lambda ws, r: ws.respond(403, "private")
    ) as server:
        monkeypatch.setattr(video_socket, "_proxy", lambda: None)
        monkeypatch.setattr(video_socket,"socket_url", lambda: f"ws://127.0.0.1:{server.socket.getsockname()[1]}"
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with pytest.raises(ValueError, match="握手未通过"):
            run()
        server.shutdown()
    assert len(s.calls) == 1 and s.calls[0]["http_status"] == 403
    assert s.calls[0]["failure_category"] == "auth_or_quota_failure"


@pytest.mark.parametrize("code, reason", [(1011, "keepalive ping timeout"), (1009, "oversized")])
def test_local_close_does_not_replay(job, monkeypatch, code, reason):
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    s, run, _ = job

    async def fail(*args):
        raise ConnectionClosedError(None, Close(code, reason))

    monkeypatch.setattr(video_socket.ResponseSocket, "_exchange", fail)
    with pytest.raises(RequestDeadline if code == 1011 else ValueError):
        run()
    assert len(s.calls) == 1 and "stream_interrupted" not in s.calls[0]
    assert s.calls[0]["response_stream"]["sent_close_code"] == code
    if code == 1011:
        assert s.calls[0]["timeout_phase"] == "responses"


def test_batch_limits_include_prior_tool_output(job, monkeypatch):
    from video_report_agent.report_runtime import client_video

    s, run, _ = job
    seen = []

    def handle(ws):
        for raw in ws:
            seen.append(json.loads(raw))
            if len(seen) == 1:
                complete(
                    ws,
                    1,
                    [
                        call("one", end_seconds=100, frames=dict(fps=0.04)),
                        call("two", start_seconds=110, end_seconds=112, modalities=["audio"]),
                    ],
                )
            else:
                complete(ws, 2, [answer()])

    # Four base64 images plus one audio clip, then a second clip in the same batch.
    monkeypatch.setattr(client_video, "MAX_BATCH_BYTES", 48)
    with socket_server(monkeypatch, handle):
        run()
    assert isinstance(seen[1]["input"][0]["output"], dict)
    assert isinstance(seen[1]["input"][1]["output"], str)
    assert len(s.original.reads) == 1


def test_websocket_batch_over_limit_keeps_incremental_cursor(job, monkeypatch):
    s, run, decoded = job
    requests = []
    batch = [
        call(
            f"k{i}",
            start_seconds=i * 10,
            end_seconds=i * 10 + 1,
            modalities=["frames"],
            frames=dict(fps=1, size=dict(width=320, height=180)),
        )
        for i in range(11)
    ]

    def handle(ws):
        for raw in ws:
            requests.append(json.loads(raw))
            i = len(requests)
            if i == 1:
                complete(ws, i, [dict(type="reasoning", encrypted_content="private"), *batch])
            elif i == 2:
                complete(ws, i, [call("aud", start_seconds=5, end_seconds=7, modalities=["audio"])])
            else:
                complete(ws, i, [answer(DRAFT)])

    with socket_server(monkeypatch, handle):
        run()
    assert requests[1]["previous_response_id"] == "resp_1"
    assert len(requests[1]["input"]) == 11
    assert [x["call_id"] for x in requests[1]["input"]] == [f"k{i}" for i in range(11)]
    assert all(isinstance(x["output"], dict) for x in requests[1]["input"][:8])
    assert all(isinstance(x["output"], str) for x in requests[1]["input"][8:])
    assert requests[2]["previous_response_id"] == "resp_2"
    assert decoded == [(5, 2)]
    assert (s.output / "report.html").exists()


def test_websocket_closed_empty_recover_keeps_incremental_cursor(job, monkeypatch):
    s, run, decoded = job
    requests = []

    def handle(ws):
        for raw in ws:
            requests.append(json.loads(raw))
            i = len(requests)
            if i == 1:
                first = call(
                    "s1",
                    start_seconds=1,
                    end_seconds=3,
                    modalities=["audio", "frames"],
                    frames=dict(fps=1, size=dict(width=320, height=180)),
                )
                complete(ws, i, [first])
            elif i <= 6:
                frame_call = call(
                    f"s{i}",
                    start_seconds=i + 2,
                    end_seconds=i + 3,
                    modalities=["frames"],
                    frames=dict(fps=1, size=dict(width=320, height=180)),
                )
                complete(ws, i, [frame_call])
            elif i == 7:
                stray = call("stray", start_seconds=5, end_seconds=7, modalities=["audio"])
                complete(ws, i, [stray])
            else:
                complete(ws, i, [answer(DRAFT)])

    with socket_server(monkeypatch, handle):
        run()
    assert requests[7]["previous_response_id"] == "resp_7"
    assert requests[7]["tool_choice"] == "none"
    assert requests[7]["input"][0]["type"] == "video_read_call_output"
    assert requests[7]["input"][0]["call_id"] == "stray"
    assert isinstance(requests[7]["input"][0]["output"], str)
    assert decoded == [(1, 2)]
    assert (s.output / "report.html").exists()
