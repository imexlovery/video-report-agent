"""Exercise actual HTTPX cancellation against loopback only, with scaled budgets."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from next_fixtures import ASTRA, endpoint

from video_report_agent.failures import RequestDeadline
from video_report_agent.report_runtime import api, build_session, config, transport
from video_report_agent.report_runtime.attempts import InterruptedCall
from video_report_agent.report_runtime.playback import Movie


@pytest.fixture
def server(monkeypatch):
    seen = []
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def reply(self, content, rid):
            self.send_response(200)
            self.send_header("x-request-id", rid)
            self.send_header("Set-Cookie", "should-never-log")
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self):
            seen.append(self.path)
            if self.path == "/slow":
                # Backpressure the request body rather than delaying its response.
                while not stop.wait(0.02) and self.rfile.read(1024):
                    pass
                return
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/files":
                self.reply(b'{"id":"file-demo","bytes":4}', "req_upload")
            elif self.path == "/headers":
                stop.wait(3)
            elif self.path == "/silent":
                self.reply(b"", "req_silent")
                stop.wait(3)
            elif self.path == "/items":
                self.reply(b"", "req_items")
                for item in [
                    dict(
                        type="video_read_call",
                        file_id="private",
                        start_seconds=1,
                        end_seconds=90,
                        modalities=["frames", "private"],
                        frames=dict(fps=0.1, size=dict(width=320, height=180)),
                    ),
                    dict(
                        type="video_read_call_output",
                        output=dict(audio="private", frames=["private"]),
                    ),
                ]:
                    line = dict(type="response.output_item.done", item=item)
                    self.wfile.write(b"data: " + json.dumps(line).encode() + b"\n\n")
                stop.wait(0.05)
                self.wfile.write(b": keepalive\n\n")
                stop.wait(3)
            elif self.path == "/normal":
                self.reply(b": keepalive\n\n", "req_ok")
                stop.wait(0.15)
                self.wfile.write(
                    b'data: {"type":"response.completed","response":{"model":"demo",'
                    b'"status":"completed","usage":{"input_tokens":10,"output_tokens":2}}}\n\n'
                )
            else:
                self.reply(b'data: {"type":"response.created","text":"private"}\n\n', "req_body")
                try:
                    while not stop.wait(0.01):
                        self.wfile.write(b"x")
                except OSError:
                    pass

        def do_DELETE(self):
            seen.append(self.path)
            if self.path == "/stall/file-demo":
                stop.wait(3)
                return
            self.reply(b'{"id":"file-demo","deleted":true}', "req_delete")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        root = f"http://127.0.0.1:{http.server_port}"
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
        endpoint(config.RESPONSES, root)
        try:
            yield root, seen
        finally:
            stop.set()
            http.shutdown()
            thread.join()


@pytest.mark.parametrize("mode", ["slow", "headers", "silent", "trickle", "items"])
def test_deadline_closes_attempt_and_reaps_acknowledged_file(server, mode, tmp_path, monkeypatch):
    root, seen = server
    monkeypatch.setattr(transport, "endpoint", lambda _: root + "/" + mode)
    path = tmp_path / "demo.mp4"
    path.write_bytes(b"demo")
    if mode == "slow":
        monkeypatch.setattr(api, "files_url", lambda: root + "/slow")
        monkeypatch.setattr(transport, "PROGRESS_INTERVAL", 0.05)
        with path.open("ab") as movie:
            movie.truncate(32 * 1024 * 1024)
    monkeypatch.setattr(Movie, "open", lambda p: Movie(p, 20, 640, 360))
    budgets = []

    def scaled(limit, *, original):
        assert original
        budgets.append(limit)
        return 0.4 if mode == "slow" or limit == 900 else 2

    monkeypatch.setattr(api, "request_timeout", scaled)
    chosen = config.selection(ASTRA, "low", provider=config.RESPONSES)
    s = build_session(tmp_path / "next", chosen, native=True, strategy="agent", trace_root=tmp_path)
    s.hosted = True
    snapshots = []
    save = s.progress

    def observe():
        save()
        upload = json.loads((s.output / "receipt.json").read_text())["playback"]["upload"]
        if "progress_at" in upload:
            snapshots.append(upload["progress_at"])

    monkeypatch.setattr(s, "progress", observe)
    started = time.monotonic()
    with pytest.raises(RequestDeadline, match="总等待时间"):
        s.run(None, video=path, original=True)
    assert 0.35 < time.monotonic() - started < 2.5
    receipt = (s.output / "receipt.json").read_text()
    trace = (tmp_path / "model-attempts.jsonl").read_text()
    for token in ("fixture-only", "should-never-log", "private", "file-demo"):
        assert token not in receipt + trace
    data = json.loads(receipt)
    assert data["status"] == "failed" and not data["priced"]
    assert not (s.output / "report.html").exists()
    start, end, task = map(json.loads, trace.splitlines())
    assert task["kind"] == "task_result" and not task["success"]
    assert task["failure_category"] == "execution_timeout"
    assert start["kind"] == "request_started" and end["kind"] == "request_finished"
    assert end["failure_category"] == "execution_timeout" and end["pricing_status"] == "unknown"
    assert not end["usage"] and data["calls"][0]["usage"] is None
    upload = data["playback"]["upload"]
    if mode == "slow":
        assert budgets == [240] and seen == ["/slow"]
        assert end["timeout_phase"] == "upload" and upload["cleanup"] == "unknown"
        assert len(set(snapshots)) >= 2
        assert 0 < upload["bytes_read"] < upload["total_bytes"]
        return
    assert budgets == [240, 900] and seen == ["/files", "/" + mode, "/files/file-demo"]
    assert upload["cleanup"] == "deleted" and upload["request_id"] == "req_upload"
    assert end["timeout_phase"] == "responses"
    info = end["response_stream"]
    assert upload["completed_at"] <= info["started_at"]
    if mode == "headers":
        assert "headers_at" not in info
    elif mode == "items":
        assert info["last_byte_at"] > info["last_event_at"]
        assert data["calls"][0]["response_stream"] == info
        assert data["playback"]["reads"] == []
        requested, output = info["completed_items"]
        assert requested["requested"] == ["frames"] and requested["width"] == 320
        assert requested["start_seconds"] == 1 and requested["end_seconds"] == 90
        assert output["has_audio"] and output["frame_count"] == 1
        assert info["event_types"]["response.output_item.done"] == dict(
            count=2, json_bytes=requested["json_bytes"] + output["json_bytes"]
        )
    elif mode == "silent":
        assert info["request_id"] == "req_silent" and "first_byte_at" not in info
    else:
        assert info["last_event"] == "response.created" and info["request_id"] == "req_body"
        assert info["headers_at"] <= info["first_byte_at"] <= info["last_event_at"]


def test_quiet_interval_within_budget_preserves_usage(server, monkeypatch):
    import socket

    root, seen = server
    resolve = socket.getaddrinfo

    def loopback(host, port, **options):
        assert host in ("offline.invalid", b"offline.invalid")
        return resolve("127.0.0.1", port, **options)

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(socket, "getaddrinfo", loopback)
    root = root.replace("127.0.0.1", "offline.invalid")
    monkeypatch.setattr(transport, "endpoint", lambda _: root + "/normal")
    monkeypatch.setattr(api, "request_timeout", lambda *a, **kw: 1)
    result = api.responses("fixture-only")("demo", "default", "fixture", [], 100)
    assert result["usage"]["output_tokens"] == 2 and seen == ["/normal"]


def test_delete_timeout_preserves_verified_cleanup_record(server, monkeypatch):
    from types import SimpleNamespace

    root, seen = server
    monkeypatch.setattr(api, "files_url", lambda: root + "/stall")
    headers = {"Authorization": "Bearer fixture-only"}
    proof = api._proof(headers, "file-demo")
    part = SimpleNamespace(upload=dict(cleanup="pending", pending_file_id="file-demo", proof=proof))
    api._delete_upload(part, headers, "file-demo", timeout=0.35)
    assert seen == ["/stall/file-demo"]
    assert part.upload == dict(cleanup="unconfirmed", pending_file_id="file-demo", proof=proof)


@pytest.mark.parametrize("late_success", [False, True])
def test_stuck_dns_times_out_without_a_late_request(monkeypatch, server, late_success):
    import socket

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    root, seen = server
    address = socket.getaddrinfo("127.0.0.1", int(root.rsplit(":", 1)[1]), type=socket.SOCK_STREAM)
    resolvers, connections = [], []
    connect = socket.socket.connect

    def observe(sock, target):
        connections.append(target)
        return connect(sock, target)

    def resolve(*args, **kw):
        resolvers.append(threading.current_thread())
        entered.set()
        release.wait(1.5)
        finished.set()
        if late_success:
            return address
        raise socket.gaierror("offline")

    monkeypatch.setattr(socket.socket, "connect", observe)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(transport, "endpoint", lambda _: "http://offline.invalid/responses")
    monkeypatch.setattr(api, "request_timeout", lambda *a, **kw: 0.25)
    started = time.monotonic()
    try:
        with pytest.raises(InterruptedCall, match="总等待时间"):
            api.responses("fixture-only")("demo", "default", "fixture", [], 100)
        assert entered.is_set() and not finished.is_set()
        assert time.monotonic() - started < 1
    finally:
        release.set()
        assert finished.wait(1)
    for thread in resolvers:
        thread.join(timeout=1)
        assert not thread.is_alive()
    assert connections == [] and seen == []
