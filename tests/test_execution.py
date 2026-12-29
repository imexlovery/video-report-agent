import json
import os
import subprocess
import sys
import time

from video_report_agent import execution
from video_report_agent.pipeline import create_run
from video_report_agent.storage import Store


def test_default_worker_deadline_matches_queued_claim(tmp_path, monkeypatch):
    run = create_run(tmp_path, "BV1aTtb6uE7d")
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    before = time.time()
    execution_id = store.claim_run(run.name)
    assert before + 1200 <= store.run(run.name)["deadline"] <= time.time() + 1200

    popen = subprocess.Popen
    deadlines = []

    def launch(command, **kwargs):
        deadlines.append(float(kwargs["env"]["VIDEO_REPORT_RUN_DEADLINE"]))
        return popen([sys.executable, "-c", "pass"], **kwargs)

    monkeypatch.setattr(execution.subprocess, "Popen", launch)
    start = time.monotonic()
    execution.generate(run, execution_id=execution_id)
    assert start + 1200 <= deadlines[0] <= time.monotonic() + 1200


def worker_with_child():
    child = (
        "import os,time; from pathlib import Path; "
        "Path('child.pid').write_text(str(os.getpid())); Path('started').touch(); "
        "time.sleep(4); Path('survived').touch()"
    )
    return (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}]); "
        "time.sleep(30)"
    )


def assert_child_stopped(tmp_path):
    assert (tmp_path / "started").exists()
    pid = int((tmp_path / "child.pid").read_text())
    end = time.monotonic() + 2
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < end, f"worker child {pid} still alive"
        time.sleep(0.02)
    assert not (tmp_path / "survived").exists()


def test_timeout_stops_worker_and_child(tmp_path, monkeypatch):
    run = create_run(tmp_path, "BV1aTtb6uE7d")
    original = subprocess.Popen
    worker = worker_with_child()

    def launch(command, **kwargs):
        return original([sys.executable, "-c", worker], cwd=tmp_path, **kwargs)

    monkeypatch.setattr(execution.subprocess, "Popen", launch)
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    metadata = store.run(run.name)["input"]
    metadata["next_runtime"] = {"original": True}
    store.metadata(run.name, metadata)
    (run / "download").mkdir()
    media = run / "download/source.mp4.part"
    media.write_bytes(b"incomplete")
    scratch = run / "next/.astra-killed"
    scratch.mkdir(parents=True)
    (scratch / "part.mp4").write_bytes(b"incomplete")
    status = execution.generate(run, timeout=1.5)
    assert not scratch.exists()
    assert not media.exists()
    assert status["state"] == "FAILED"
    assert status["error_category"] == "EXECUTION_TIMEOUT"
    assert_child_stopped(tmp_path)
    assert json.loads((run / "status.json").read_text())["state"] == "FAILED"


def test_worker_completes_without_provider_call(tmp_path):
    run = create_run(tmp_path, "BV1aTtb6uE7d")
    # Invalid input fails inside the actual worker before network/provider work.
    path = run / "input.json"
    metadata = json.loads(path.read_text())
    metadata["url"] = "https://example.com/invalid"
    Store(tmp_path / "state.sqlite3", initialize=False).metadata(run.name, metadata)
    status = execution.generate(run, timeout=10)
    assert status["state"] == "FAILED"
    assert status["error_category"] == "INPUT_REJECTED"


def test_timeout_restores_interrupted_style_before_capturing_documents(tmp_path, monkeypatch):
    run = create_run(tmp_path, "BV1aTtb6uE7d")
    original = subprocess.Popen
    code = (
        "import json,time; from pathlib import Path; "
        "Path('style').mkdir(); "
        "Path('style/before.html').write_text('<html>before</html>'); "
        "Path('style/result.json').write_text(json.dumps("
        "{'status':'fallback','reason':'interrupted'})); "
        "Path('report.html').write_text('<html>candidate</html>'); "
        "time.sleep(30)"
    )

    def launch(_command, **kwargs):
        return original([sys.executable, "-c", code], cwd=run, **kwargs)

    monkeypatch.setattr(execution.subprocess, "Popen", launch)
    status = execution.generate(run, timeout=0.8)
    assert status["state"] == "FAILED"
    assert (run / "report.html").read_text() == '<html>before</html>'
    documents = Store(tmp_path / "state.sqlite3", initialize=False).documents(run.name)
    assert documents["style/before.html"] == '<html>before</html>'
    assert json.loads(documents["style/result.json"])["reason"] == "interrupted"
    assert "candidate" in documents["style/candidate.html"]
    assert documents["style/delivered.html"] == '<html>before</html>'


def test_worker_loss_recovers_evidence_draft(tmp_path, monkeypatch):
    run = create_run(tmp_path, "BV1aTtb6uE7d")
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    store.metadata(run.name, dict(store.run(run.name)["input"], next_runtime={"original": True}))
    original = subprocess.Popen

    def launch(_command, **kwargs):
        output = run / ".next-job/next"
        output.mkdir(parents=True)
        (output / "evidence-draft.txt").write_text("待核验原稿")
        (output / "draft.txt").write_text("已验稿")
        (output / "draft.tmp").write_text("中断写入")
        return original([sys.executable, "-c", "raise SystemExit(1)"], cwd=run, **kwargs)

    monkeypatch.setattr(execution.subprocess, "Popen", launch)
    assert execution.generate(run, timeout=5)["state"] == "FAILED"
    assert store.documents(run.name)["next/evidence-draft.txt"] == "待核验原稿"
    assert store.documents(run.name)["next/draft.txt"] == "已验稿"
    assert "next/draft.tmp" not in store.documents(run.name)
    assert not store.html(run.name)
    assert not (run / ".next-job").exists()


def test_cancel_stops_worker_and_child(tmp_path, monkeypatch):
    import threading

    run = create_run(tmp_path, "BV1aTtb6uE7d")
    original = subprocess.Popen
    worker = worker_with_child()

    def launch(command, **kwargs):
        return original([sys.executable, "-c", worker], cwd=tmp_path, **kwargs)

    def cancel():
        end = time.monotonic() + 4
        while not (tmp_path / "started").exists():
            if time.monotonic() >= end:
                return
            time.sleep(0.01)
        (run / "cancel.requested").touch()

    monkeypatch.setattr(execution.subprocess, "Popen", launch)
    thread = threading.Thread(target=cancel, daemon=True)
    thread.start()
    from video_report_agent.trace import RunTrace

    RunTrace(run).emit("stage_start", "test-agent", "agent")
    status = execution.generate(run, timeout=5)
    thread.join(timeout=1)
    assert status["state"] == "CANCELLED"
    events = [json.loads(line) for line in (run / "run.trace.jsonl").read_text().splitlines()]
    assert events[-1]["type"] == "run_cancelled"
    assert events[-2]["type"] == "stage_end"
    assert events[-2]["status"] == "cancelled"
    assert_child_stopped(tmp_path)
    assert json.loads((run / "status.json").read_text())["state"] == "CANCELLED"


def test_worker_registration_failure_still_terminates_launched_process(tmp_path, monkeypatch):
    run = create_run(tmp_path, "BV1aTtb6uE7d")
    original = subprocess.Popen
    processes = []
    code = (
        "import time; from pathlib import Path; time.sleep(1); "
        "Path('survived').touch(); time.sleep(30)"
    )

    def launch(command, **options):
        process = original([sys.executable, "-c", code], cwd=run, **options)
        processes.append(process)
        return process

    monkeypatch.setattr(execution.subprocess, "Popen", launch)
    monkeypatch.setattr(
        Store,
        "worker",
        lambda *args, **options: (_ for _ in ()).throw(RuntimeError("worker registration fault")),
    )
    status = execution.generate(run, timeout=5)
    assert status["state"] == "FAILED" and status["error"] == "worker registration fault"
    assert processes[0].poll() is not None
    time.sleep(1.1)
    assert not (run / "survived").exists()


def test_cancel_during_final_wait_skips_next_draft_capture(tmp_path, monkeypatch):
    run = create_run(tmp_path, "BV1aTtb6uE7d")
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    store.metadata(run.name, dict(store.run(run.name)["input"], next_runtime={"original": True}))

    class Worker:
        pid = 99999999
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if self.returncode is None:
                (run / "next").mkdir()
                (run / "next/draft.txt").write_text("不应保留")
                (run / "cancel.requested").touch()
                self.returncode = 0
            return self.returncode

    monkeypatch.setattr(execution.subprocess, "Popen", lambda *a, **kw: Worker())
    monkeypatch.setattr(execution.os, "killpg", lambda *a: None)
    assert execution.generate(run, timeout=5)["state"] == "CANCELLED"
    assert "next/draft.txt" not in store.documents(run.name)
    assert not (run / "next/draft.txt").exists()


def test_stats_error_after_worker_exit_cannot_erase_saved_report(tmp_path, monkeypatch, caplog):
    run = create_run(tmp_path, "BV1aTtb6uE7d")
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    execution_id = store.claim_run(run.name)
    popen = subprocess.Popen

    def launch(command, **kwargs):
        store.save_report(run, execution_id, "<p>合成报告</p>")
        store.result(run.name, execution_id, {"state": "RENDERED"})
        return popen([sys.executable, "-c", "pass"], **kwargs)

    def unavailable(*args, **kw):
        raise OSError("synthetic statistics failure")

    monkeypatch.setattr(execution.subprocess, "Popen", launch)
    monkeypatch.setattr(Store, "statistics", unavailable)
    assert execution.generate(run, execution_id=execution_id)["state"] == "RENDERED"
    assert store.run(run.name)["finalized"]
    assert store.html(run.name) == "<p>合成报告</p>"
    assert run.name in caplog.text and "statistics" in caplog.text
