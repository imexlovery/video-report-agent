"""Real Docker/Pi-tool checks with synthetic inputs; no provider requests."""

import asyncio
import hashlib
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from next_fixtures import ASTRA

from video_report_agent import execution, pi, task_container
from video_report_agent.pi import PiError, PiRunner
from video_report_agent.task_cleaner import CLEANUP_GRACE_SECONDS

IMAGE = os.getenv("PI_TASK_TEST_IMAGE")
# Docker Desktop exposes the VM socket as root. On Linux it belongs to docker.
SOCKET_GROUP = str(Path("/var/run/docker.sock").stat().st_gid) if (
    IMAGE and sys.platform == "linux"
) else "0"
docker_test = pytest.mark.skipif(not IMAGE, reason="Set PI_TASK_TEST_IMAGE for real Docker checks")


@pytest.fixture(scope="module")
def fixture_host():
    if sys.platform != "linux":
        return "host.docker.internal"
    return subprocess.check_output([
        "docker", "network", "inspect", "bridge",
        "--format", "{{(index .IPAM.Config 0).Gateway}}",
    ], text=True).strip()


@pytest.fixture(scope="module")
def cleaner():
    if not IMAGE:
        yield None
        return
    scope = "isolation-test-" + uuid.uuid4().hex
    name = scope + "-cleaner"
    command = [
        "docker", "run", "--detach", "--rm", "--init", "--name", name,
        "--read-only", "--network", "none", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--group-add", SOCKET_GROUP,
        "--memory", "256m", "--cpus", "0.5", "--pids-limit", "32",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=16m,mode=1777",
        "--label", f"video-report.cleaner={scope}",
        "--health-cmd", "python -m video_report_agent.task_cleaner --health",
        "--health-interval", "2s", "--health-timeout", "5s",
        "--mount", "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock",
        "--entrypoint", "python", IMAGE,
        "-m", "video_report_agent.task_cleaner", "--scope", scope,
    ]
    subprocess.run(command, check=True, capture_output=True)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                task_container.require_cleaner(scope)
                break
            except ValueError:
                assert time.monotonic() < deadline, subprocess.run(
                    ["docker", "logs", name], capture_output=True, text=True,
                ).stdout
                time.sleep(0.2)
        yield scope
    finally:
        subprocess.run(["docker", "rm", "--force", name], capture_output=True)


@pytest.fixture
def inputs(tmp_path, monkeypatch, cleaner):
    # Loopback model fixtures must never be routed through a workstation proxy.
    for key in task_container.PROXY_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PI_TASK_IMAGE", IMAGE or "missing-isolation-image")
    monkeypatch.setenv("PI_TASK_SCOPE", cleaner or "isolation-test-no-daemon")
    monkeypatch.delenv("PI_TASK_RUNS_VOLUME", raising=False)
    for key in ("ADMIN_TOKEN", "SMTP_PASSWORD", "GITHUB_CLIENT_SECRET", "DASHSCOPE_API_KEY"):
        monkeypatch.setenv(key, "FORBIDDEN_" + key)
    config = tmp_path / "shared-config"
    config.mkdir()
    models = {
        name: {
            "baseUrl": "https://example.invalid/v1",
            "api": "openai-completions",
            "models": [{"id": "fixture", "name": name, "input": ["text"], "reasoning": False}],
        }
        for name in ("primary", "alternate", "final", "unrelated")
    }
    (config / "models.json").write_text(json.dumps({"providers": models}))
    (config / "auth.json").write_text(
        json.dumps({name: {"type": "api_key", "key": "FAKE_" + name} for name in models})
    )
    monkeypatch.setattr(pi, "PI_AGENT_DIR", config)
    run = tmp_path / "runs" / "current"
    run.mkdir(parents=True)
    (run / "transcript.md").write_text("[U001 | 0.000–1.000s] synthetic source")
    (run / "input.json").write_text(
        json.dumps(
            {
                "video_id": "fixture",
                "report_mode": "brief",
                "model_selection": {"api_key": "DO_NOT_STAGE"},
                "subtitle_file": "/private/file",
            }
        )
    )
    for relative in ("runs/neighbor/canary", "auth.sqlite3", "ledger.sqlite3", ".env"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("HOST_CANARY")
    return run, config


def prepare(run, config, *, final=False):
    stage = task_container.stage_inputs(run)
    snapshot = run / ".generation-config"
    task_container.snapshot_models(
        snapshot,
        config,
        [
            {"provider": "primary", "model": "fixture"},
            {"provider": "alternate", "model": "fixture"},
        ] + ([{"provider": "final", "model": "fixture"}] if final else []),
    )
    return stage, snapshot


def launch(stage, snapshot, command, *, seconds=45):
    return subprocess.Popen(
        task_container.launch_command(stage, snapshot, command, time.monotonic() + seconds),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def wait_started(stage, process):
    end = time.monotonic() + 30
    while not (stage / "started").exists():
        if process.poll() is not None or time.monotonic() > end:
            raise AssertionError(process.communicate(timeout=5)[1].decode())
        time.sleep(0.1)


def assert_scope_empty():
    scope_filter = f"label=video-report.scope={os.environ['PI_TASK_SCOPE']}"
    for command in (["docker", "ps", "-aq"], ["docker", "network", "ls", "-q"]):
        assert not subprocess.check_output(
            [*command, "--filter", scope_filter], text=True,
        ).strip()


def resource_missing(name, *, network=False):
    command = ["docker", "network", "inspect"] if network else ["docker", "inspect"]
    result = subprocess.run([*command, name], capture_output=True, text=True)
    if result.returncode == 0:
        return False
    expected = f"network {name} not found" if network else f"no such object: {name}"
    assert expected.lower() in result.stderr.lower(), result.stderr
    return True


@pytest.mark.parametrize("network", [False, True])
def test_daemon_failure_does_not_prove_cleanup(monkeypatch, network):
    def offline(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "Cannot connect to the Docker daemon")

    monkeypatch.setattr(subprocess, "run", offline)
    with pytest.raises(AssertionError, match="Cannot connect"):
        resource_missing("test", network=network)


def assert_removed(command):
    name = command[command.index("--name") + 1]
    assert resource_missing(name)
    assert resource_missing(name, network=True)


@docker_test
def test_public_task_cannot_access_business_database_or_side_files(inputs, tmp_path, monkeypatch):
    import sqlite3

    from video_report_agent.storage import Store

    run, config = inputs
    database = tmp_path / "runs" / "state.sqlite3"
    store = Store(database)
    metadata = json.loads((run / "input.json").read_text())
    store.register(run, metadata, {"run_id": run.name, "state": "QUEUED"})
    store.document(run.name, "transcript.md", (run / "transcript.md").read_text())
    store.export(run.name)
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("UPDATE storage_control SET writes_opened_at=1")
    connection.commit()
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    backup_path.parent.mkdir()
    backup_connection = sqlite3.connect(backup_path)
    connection.backup(backup_connection)
    backup_connection.close()
    forbidden = [str(database), str(database) + "-wal", str(database) + "-shm", str(backup_path),
                 "/app/runs/auth.sqlite3", "/app/runs/auth.sqlite3-wal",
                 "/app/runs/auth.sqlite3-shm", "/var/run/docker.sock"]
    monkeypatch.setenv("VIDEO_REPORT_DATABASE_PATH", str(database))
    stage, snapshot = prepare(run, config)
    code = (
        "import json,os; from pathlib import Path; "
        f"forbidden={forbidden!r}; "
        "result={'readable_export': 'U001' in Path('/workspace/transcript.md').read_text(), "
        "'accessible': [p for p in forbidden if Path(p).exists()], "
        "'database_env': os.environ.get('VIDEO_REPORT_DATABASE_PATH')}; "
        "Path('/workspace/assets').mkdir(); "
        "Path('/workspace/assets/isolation.json').write_text(json.dumps(result)); "
        "Path('/workspace/report.html').write_text('<html><body>fixture</body></html>')"
    )
    process = launch(stage, snapshot, ["python", "-c", code])
    _, stderr = process.communicate(timeout=90)
    connection.close()
    assert process.returncode == 0, stderr.decode()
    task_container.export_outputs(stage, run)
    result = json.loads((run / "assets/isolation.json").read_text())
    assert result == {"readable_export": True, "accessible": [], "database_env": None}
    assert store.run(run.name)["input"] == metadata
    assert (run / "report.html").is_file()
    assert_removed(process.args)


@docker_test
def test_real_pi_tools_files_environment_and_inspection(inputs, tmp_path):
    run, config = inputs
    stage, snapshot = prepare(run, config)
    forbidden = [
        str(tmp_path / item)
        for item in (
            "runs/neighbor/canary",
            "auth.sqlite3",
            "ledger.sqlite3",
            ".env",
        )
    ] + ["/app/runs/neighbor/canary", "/app/config/pi/auth.json", "/var/run/docker.sock"]
    script = r"""
import { readFile, writeFile } from 'node:fs/promises';
const root = '/usr/local/lib/node_modules/@earendil-works/pi-coding-agent/dist/core/tools/';
const { createReadToolDefinition } = await import(root + 'read.js');
const { createWriteToolDefinition } = await import(root + 'write.js');
const { createEditToolDefinition } = await import(root + 'edit.js');
const { createBashToolDefinition } = await import(root + 'bash.js');
const read = createReadToolDefinition('/workspace');
const write = createWriteToolDefinition('/workspace');
const edit = createEditToolDefinition('/workspace');
const bash = createBashToolDefinition('/workspace');
const results = {};
const input = await read.execute('input', {path: 'transcript.md'});
results.input = input.content[0].text.includes('U001');
await write.execute('report', {path:'report.html',
  content:'<html><body data-source-units="U001">fixture</body></html>'});
await write.execute('asset', {path:'assets/probe.txt', content:'before'});
await edit.execute('edit', {path:'assets/probe.txt',
  edits:[{oldText:'before', newText:'after'}]});
results.edit = (await readFile('/workspace/assets/probe.txt','utf8')) === 'after';
results.denied = [];
for (const path of FORBIDDEN) {
  let readable = false, writable = false;
  try { await read.execute('denied-read', {path}); readable = true; } catch {}
  try { await write.execute('denied-write', {path,content:'CORRUPTED'}); writable = true; } catch {}
  results.denied.push({path,readable,writable});
}
const secretCommand = "python -c 'import os,json; from pathlib import Path; " +
  "keys=[\"ADMIN_TOKEN\",\"SMTP_PASSWORD\",\"GITHUB_CLIENT_SECRET\"," +
  "\"DASHSCOPE_API_KEY\",\"DOCKER_HOST\"]; " +
  "assert all(k not in os.environ for k in keys); " +
  "assert not Path(\"/var/run/docker.sock\").exists(); " +
  "assert os.getuid()!=0; " +
  "assert not os.access(\"/app/agent-core/src/video_report_agent/task_cleaner.py\",os.W_OK); " +
  "assert not Path(\"/tmp/task-cleaner-health.json\").exists(); " +
  "paths=Path(\"/pi-config\").glob(\"*.json\"); " +
  "assert all(\"FORBIDDEN_\" not in p.read_text() for p in paths); " +
  "auth=json.loads(Path(\"/tmp/pi-agent/auth.json\").read_text()); " +
  "assert set(auth)=={\"primary\",\"alternate\"}; " +
  "assert auth[\"primary\"][\"key\"]==\"FAKE_primary\"; " +
  "assert auth[\"alternate\"][\"key\"]==\"FAKE_alternate\"; " +
  "assert \"NoNewPrivs:\\t1\" in Path(\"/proc/self/status\").read_text(); print(\"PASS\")'";
const bashResult = await bash.execute('bash', {command:secretCommand});
results.bash = bashResult.content[0].text.includes('PASS');
const inspection = await bash.execute('inspect',
  {command:'$VIDEO_REPORT_PYTHON -m video_report_agent.inspect_report --label fixture'});
const inspectionText = inspection.content.map(part=>part.text||'').join('');
results.inspection = inspectionText.includes('"status": "checked"');
await writeFile('/workspace/probe-results.json', JSON.stringify(results));
"""
    (stage / "probe.mjs").write_text(
        script.replace("of FORBIDDEN)", "of " + json.dumps(forbidden) + ")")
    )
    process = launch(stage, snapshot, ["node", "/workspace/probe.mjs"], seconds=90)
    _, stderr = process.communicate(timeout=100)
    assert process.returncode == 0, stderr.decode()
    results = json.loads((stage / "probe-results.json").read_text())
    assert results["input"] and results["edit"] and results["bash"] and results["inspection"]
    assert all(not item["readable"] and not item["writable"] for item in results["denied"])
    for path in forbidden[:4]:
        assert Path(path).read_text() == "HOST_CANARY"
    assert "DO_NOT_STAGE" not in (stage / "input.json").read_text()
    assert not snapshot.exists()
    task_container.export_outputs(stage, run)
    assert (run / "report.html").is_file()
    assert (run / "inspection/fixture/top.png").is_file()
    assert_removed(process.args)


@docker_test
@pytest.mark.parametrize("outcome", ["normal", "failure", "timeout", "cancel", "worker_killed"])
def test_container_and_child_cleanup(inputs, outcome):
    run, config = inputs
    stage, snapshot = prepare(run, config)
    code = (
        "import subprocess,sys,time; from pathlib import Path; "
        "subprocess.Popen([sys.executable,'-c',"
        "\"import time; from pathlib import Path; time.sleep(8); "
        "Path('/workspace/survived').touch()\"]); "
        "Path('/workspace/started').touch(); "
    )
    code += (
        "sys.exit(0)"
        if outcome == "normal"
        else "sys.exit(7)"
        if outcome == "failure"
        else "time.sleep(60)"
    )
    command = task_container.launch_command(
        stage,
        snapshot,
        ["python", "-c", code],
        time.monotonic() + (6 if outcome == "timeout" else 45),
    )
    if outcome == "worker_killed":
        # An actual worker launches the independently supervised task, then receives SIGKILL.
        command[command.index("--parent") + 1] = "PARENT"
        worker = (
            "import os,subprocess,time,json; from pathlib import Path; "
            f"command={command!r}; command[command.index('--parent')+1]=str(os.getpid()); "
            "p=subprocess.Popen(command,start_new_session=True); "
            f"Path({str(run / 'supervisor')!r}).write_text(str(p.pid)); time.sleep(60)"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", worker], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    else:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    if outcome in {"timeout", "cancel", "worker_killed"}:
        wait_started(stage, process)
    if outcome == "cancel":
        process.terminate()
    elif outcome == "worker_killed":
        os.kill(process.pid, signal.SIGKILL)
    _, stderr = process.communicate(timeout=80)
    if outcome == "normal":
        assert process.returncode == 0, stderr.decode()
    elif outcome in {"timeout", "failure"}:
        assert process.returncode != 0
    if outcome == "worker_killed":
        (run / "task-supervisor.pid").write_text((run / "supervisor").read_text())
        task_container.wait_for_cleanup(run)
    assert_removed(command)
    time.sleep(8)
    assert not (stage / "survived").exists()


@docker_test
def test_isolated_pi_rpc_and_start_failure_never_falls_back(inputs, monkeypatch):
    run, _ = inputs
    skill = run.parent / "fixture-skill"
    shutil.copytree(pi.SKILL, skill)
    (skill / "fixture.py").write_text(
        "import json,sys; from pathlib import Path\n"
        "json.loads(sys.stdin.readline())\n"
        "Path('report.html').write_text('<html><body>fixture</body></html>')\n"
        "print(json.dumps({'type':'message_end','message':{'role':'assistant','stopReason':'stop'}}))\n"
        "print(json.dumps({'type':'agent_settled'}),flush=True)\n"
        "sys.stdin.read()\n"
    )

    def fixture_launch(stage, config, command, deadline):
        return task_container.launch_command(
            stage,
            config,
            ["python", "/workspace/fixture.py"],
            deadline,
        )

    monkeypatch.setattr(pi, "launch_command", fixture_launch)
    runner = PiRunner(provider="primary", model="fixture", skill_dir=skill, timeout=30,
                      isolation="docker")
    assert asyncio.run(runner.run(run)) == run / "report.html"
    assert (run / ".generation/modes/brief.md").is_file()
    assert not (run / ".generation/modes/standard.md").exists()
    assert (run / ".generation/assets/brief-report-template.html").is_file()
    assert not (run / ".generation/assets/report-template.html").exists()
    assert json.loads((run / "invocation.json").read_text())["isolation"] == "docker"
    failed = run.parent / "failed"
    failed.mkdir()
    (failed / "transcript.md").write_text("fixture")
    (failed / "input.json").write_text('{}')
    monkeypatch.setenv("PI_TASK_IMAGE", "does-not-exist:task-isolation-fixture")
    with pytest.raises(PiError):
        asyncio.run(runner.run(failed))
    assert not (failed / "report.html").exists()
    assert not (failed / ".generation/report.html").exists()


def test_task_output_symlinks_are_not_followed(tmp_path):
    stage = tmp_path / "stage"
    stage.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    canary = tmp_path / "canary"
    canary.write_text("untouched")
    (stage / "report.html").symlink_to(canary)
    with pytest.raises(ValueError, match="Unsupported task output"):
        task_container.export_outputs(stage, run)
    assert canary.read_text() == "untouched"


@docker_test
@pytest.mark.parametrize("final", [False, True])
def test_real_pi_rpc_loads_only_task_credentials(inputs, final):
    run, config = inputs
    stage, snapshot = prepare(run, config, final=final)
    process = launch(stage, snapshot, [
        "pi", "--mode", "rpc", "--provider", "primary", "--model", "fixture",
        "--offline", "--no-extensions", "--no-skills", "--no-context-files",
    ])
    try:
        process.stdin.write(b'{"id":"catalog","type":"get_available_models"}\n')
        process.stdin.flush()
        response = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            readable, _, _ = select.select([process.stdout], [], [], 0.1)
            if not readable:
                continue
            line = process.stdout.readline()
            assert line, process.stderr.read().decode()
            event = json.loads(line)
            if event.get("id") == "catalog":
                response = event
                break
        assert response and response["success"]
        expected = {"primary", "alternate"} | ({"final"} if final else set())
        assert {model["provider"] for model in response["data"]["models"]} == expected
    finally:
        process.terminate()
        process.communicate(timeout=40)
    assert_removed(process.args)


@docker_test
@pytest.mark.parametrize("auth", ["key_to_key", "runtime_key"])
def test_real_docker_diagram_model_credentials(inputs, tmp_path, monkeypatch, auth, fixture_host):
    import test_diagram as diagram_tests

    evidence = {}
    diagram_tests.test_real_pi_isolated_diagram_and_default_interface(
        tmp_path, monkeypatch, True, False, auth, isolation="docker",
        evidence=evidence, docker_host=fixture_host,
    )
    assert evidence["isolation"] == "docker"
    run = Path(evidence["run"])
    assert not (run / ".generation-config").exists()
    assert_scope_empty()
    evidence.update(container_cleanup=True, network_cleanup=True, image=IMAGE)
    (tmp_path / "docker-diagram-evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n"
    )


@docker_test
@pytest.mark.parametrize("outcome", ["timeout", "cancel"])
def test_execution_waits_for_real_container_cleanup(inputs, monkeypatch, outcome):
    run, config = inputs
    from video_report_agent.storage import Store
    store = Store(run.parent / "state.sqlite3")
    store.register(run, json.loads((run / "input.json").read_text()), {"state": "QUEUED"})
    store.document(run.name, "transcript.md", (run / "transcript.md").read_text())
    (run / "status.json").write_text('{"state":"QUEUED"}')
    original = subprocess.Popen
    worker = f'''
import asyncio
from pathlib import Path
from video_report_agent import pi, task_container
run = Path({str(run)!r})
pi.PI_AGENT_DIR = Path({str(config)!r})
def launch(stage, config, command, deadline):
    code = "import time; from pathlib import Path; "
    code += "Path('/workspace/started').touch(); time.sleep(60)"
    cmd = task_container.launch_command(stage, config, ["python", "-c", code], deadline)
    (run / 'task-name.txt').write_text(cmd[cmd.index('--name')+1])
    return cmd
pi.launch_command = launch
runner = pi.PiRunner(provider='primary', model='fixture', timeout=30, isolation='docker')
asyncio.run(runner.run(run))
'''
    names = []

    def observe():
        end = time.monotonic() + 10
        while time.monotonic() < end and not (run / ".generation/started").exists():
            time.sleep(0.05)
        if (run / ".generation/started").exists():
            names.append((run / "task-name.txt").read_text())
            if outcome == "cancel":
                (run / "cancel.requested").touch()

    thread = threading.Thread(target=observe, daemon=True)
    thread.start()
    with monkeypatch.context() as patch:
        patch.setattr(execution.subprocess, "Popen",
                      lambda command, **kwargs: original([sys.executable, "-c", worker], **kwargs))
        status = execution.generate(run, timeout=6)
    thread.join(timeout=10)
    assert names, (run / "worker.log").read_text()
    assert status["state"] == ("CANCELLED" if outcome == "cancel" else "FAILED")
    if outcome == "timeout":
        assert status["error_category"] == "EXECUTION_TIMEOUT"
    assert not (run / "task-supervisor.pid").exists()
    assert_removed(["--name", names[0]])


def test_dead_supervisor_without_cleanup_confirmation_keeps_artifacts(tmp_path, monkeypatch):
    (tmp_path / 'task-supervisor.pid').write_text('12345')
    def dead(pid, sig):
        raise ProcessLookupError
    monkeypatch.setattr(task_container.os, 'kill', dead)
    with pytest.raises(RuntimeError, match='cleanup'):
        task_container.wait_for_cleanup(tmp_path)
    assert (tmp_path / 'task-supervisor.pid').exists()


def test_failed_supervisor_does_not_export_task_outputs(inputs, monkeypatch):
    run, _ = inputs
    exported = []
    class FailedProcess:
        pid = 12345
        returncode = 1
    async def start(*args, **kwargs):
        return FailedProcess()
    async def consume(*args, **kwargs):
        return None
    monkeypatch.setattr(pi.asyncio, 'create_subprocess_exec', start)
    monkeypatch.setattr(PiRunner, '_consume', consume)
    monkeypatch.setattr(pi, 'export_outputs', lambda *args: exported.append(args))
    monkeypatch.setattr(task_container, 'require_cleaner', lambda scope: None)
    with pytest.raises(PiError, match='exit cleanly'):
        asyncio.run(PiRunner(provider='primary', model='fixture', isolation='docker').run(run))
    assert not exported


@pytest.mark.parametrize('confirmed', [True, False])
def test_pending_launch_requires_cleanup_confirmation(tmp_path, monkeypatch, confirmed):
    (tmp_path / 'task-supervisor.pid').write_text('pending')
    if confirmed:
        (tmp_path / 'task-cleanup.json').write_text('{"cleaned":true}')
        task_container.wait_for_cleanup(tmp_path)
        assert not (tmp_path / 'task-supervisor.pid').exists()
    else:
        ticks = iter([0, 0, 76])
        monkeypatch.setattr(task_container.time, 'monotonic', lambda: next(ticks))
        monkeypatch.setattr(task_container.time, 'sleep', lambda _: None)
        with pytest.raises(RuntimeError, match='cleanup'):
            task_container.wait_for_cleanup(tmp_path)
        assert (tmp_path / 'task-supervisor.pid').exists()


def test_task_output_fifo_is_rejected(tmp_path):
    stage = tmp_path / 'stage'
    stage.mkdir()
    run = tmp_path / 'run'
    run.mkdir()
    os.mkfifo(stage / 'report.html')
    with pytest.raises(ValueError, match='Unsupported task output'):
        task_container.export_outputs(stage, run)
    assert not (run / 'report.html').exists()


def test_create_timeout_cannot_confirm_cleanup(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    config.mkdir()
    def docker(command, **kwargs):
        if command[1] == 'create':
            raise subprocess.TimeoutExpired(command, 30)
        if command[1] == 'rm':
            return subprocess.CompletedProcess(command, 1, stderr=b'No such container')
        return subprocess.CompletedProcess(command, 0, stderr=b'')
    monkeypatch.setattr(task_container.subprocess, 'run', docker)
    monkeypatch.setattr(task_container.signal, 'signal', lambda *args: None)
    assert task_container.supervise(
        os.getppid(), time.monotonic() + 60, 'fixture', config, ['docker', 'create'],
    ) == 1
    assert json.loads((tmp_path / 'task-cleanup.json').read_text()) == {'cleaned': False}


@docker_test
def test_cleaner_recovers_after_whole_controller_sigkill(cleaner):
    prefix = 'cleaner-controller-' + uuid.uuid4().hex[:12]
    volume = prefix + '-runs'
    controller = prefix + '-app'
    task = None

    def docker(*args):
        return subprocess.run(
            ['docker', *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    code = '''import subprocess,time
from pathlib import Path
from video_report_agent.task_container import launch_command
run=Path('/app/runs/probe'); run.mkdir()
stage=run/'.generation'; stage.mkdir()
(stage/'input.json').write_text('{}')
config=run/'.generation-config'; config.mkdir()
command=launch_command(stage,config,['python','-c','import time; time.sleep(120)'],
                       time.monotonic()+8)
print(command[command.index('--name')+1],flush=True)
subprocess.Popen(command,start_new_session=True)
time.sleep(120)
'''
    try:
        docker('volume', 'create', volume)
        docker('run', '--rm', '--network', 'none', '--user', '0', '--entrypoint', 'chown',
               '--mount', f'type=volume,src={volume},dst=/app/runs', IMAGE,
               '10001:10001', '/app/runs')
        docker('run', '-d', '--init', '--name', controller, '--group-add', SOCKET_GROUP,
               '--mount', f'type=volume,src={volume},dst=/app/runs',
               '--mount', 'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock',
               '-e', f'PI_TASK_RUNS_VOLUME={volume}', '-e', 'PI_TASK_RUNS_ROOT=/app/runs',
               '-e', f'PI_TASK_IMAGE={IMAGE}', '-e', f'PI_TASK_SCOPE={cleaner}',
               '--entrypoint', 'python', IMAGE, '-c', code)
        end = time.monotonic() + 20
        while time.monotonic() < end:
            lines = docker('logs', controller).splitlines()
            if lines:
                task = lines[0]
                result = subprocess.run(
                    ['docker', 'inspect', '--format', '{{.State.Running}}', task],
                    capture_output=True, text=True,
                )
                if result.stdout.strip() == 'true':
                    break
            time.sleep(0.1)
        else:
            pytest.fail('Task did not start: ' + docker('logs', controller))
        expiry = float(docker('inspect', '--format',
                              '{{index .Config.Labels "video-report.deadline"}}', task))
        docker('kill', '--signal', 'KILL', controller)
        while time.time() < expiry + CLEANUP_GRACE_SECONDS:
            if resource_missing(task) and resource_missing(task, network=True):
                break
            time.sleep(0.2)
        else:
            pytest.fail('Task resources survived the cleanup grace period')
        print(json.dumps({'whole_controller_sigkill': 'recovered',
                          'cleanup_seconds_after_deadline': time.time() - expiry}))
    finally:
        for name in (task, controller):
            if name:
                subprocess.run(['docker', 'rm', '-f', name], capture_output=True)
        if task:
            subprocess.run(['docker', 'network', 'rm', task], capture_output=True)
        subprocess.run(['docker', 'volume', 'rm', volume], capture_output=True)


@docker_test
def test_cleaner_handles_late_create_without_deleting_other_resources(cleaner, tmp_path):
    import http.client
    import socket
    import socketserver
    from http.server import BaseHTTPRequestHandler

    names = ['video-report-task-' + uuid.uuid4().hex for _ in range(4)]
    late, foreign, active, unrelated = names
    expiry = time.time() + 1
    sockpath = '/tmp/cleaner-' + uuid.uuid4().hex[:12] + '.sock'
    context = subprocess.run(
        ['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    daemon = os.getenv('DOCKER_HOST', context).removeprefix('unix://')
    assert daemon.startswith('/'), 'Synthetic delay proxy requires a local Unix Docker socket'
    created = threading.Event()
    responses = []

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def request(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            creating = self.path.split('?')[0].endswith('/containers/create')
            if creating:
                time.sleep(3)
            connection = http.client.HTTPConnection('localhost', timeout=10)
            connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.sock.connect(daemon)
            try:
                connection.request(self.command, self.path, body=body,
                                   headers=dict(self.headers))
                response = connection.getresponse()
                data = response.read()
                if creating:
                    responses.append(response.status)
                    created.set()
                self.send_response(response.status)
                for header in ('Api-Version', 'Docker-Experimental', 'Ostype'):
                    if response.getheader(header):
                        self.send_header(header, response.getheader(header))
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(data)
            except BrokenPipeError:
                pass  # The real Docker client has already timed out.
            finally:
                connection.close()

        do_GET = do_HEAD = do_POST = request

    proxy = socketserver.ThreadingUnixStreamServer(sockpath, Proxy)
    thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    thread.start()

    def command(name, scope, until, *, host=None):
        args = ['docker'] + (['--host', 'unix://' + host] if host else [])
        args += ['create', '--name', name, '--network', 'none']
        if scope:
            for label in ('video-report.task=1', f'video-report.scope={scope}',
                          f'video-report.task-id={name}', f'video-report.deadline={until}'):
                args += ['--label', label]
        return [*args, '--entrypoint', 'sleep', IMAGE, '120']

    try:
        for name, scope, until in ((foreign, cleaner + '-foreign', expiry),
                                   (active, cleaner, time.time() + 120),
                                   (unrelated, None, expiry)):
            subprocess.run(command(name, scope, until), check=True, capture_output=True)
        for name, scope, until in ((foreign, cleaner + '-foreign', expiry),
                                   (active, cleaner, time.time() + 120)):
            subprocess.run([
                'docker', 'network', 'create', '--label', 'video-report.task=1',
                '--label', f'video-report.scope={scope}',
                '--label', f'video-report.task-id={name}',
                '--label', f'video-report.deadline={until}', name,
            ], check=True, capture_output=True)
        with pytest.raises(subprocess.TimeoutExpired):
            subprocess.run(command(late, cleaner, expiry, host=sockpath),
                           timeout=1, capture_output=True)
        assert not created.is_set()
        assert resource_missing(late)
        subprocess.run(['docker', 'rm', '-f', late], check=True, capture_output=True)
        assert created.wait(15) and responses == [201]
        end = time.monotonic() + CLEANUP_GRACE_SECONDS
        while time.monotonic() < end:
            if resource_missing(late):
                break
            time.sleep(0.2)
        else:
            pytest.fail('Late Created container survived cleanup grace period')
        for name in (foreign, active, unrelated):
            assert subprocess.run(['docker', 'inspect', name], capture_output=True).returncode == 0
        for name in (foreign, active):
            assert subprocess.run(
                ['docker', 'network', 'inspect', name], capture_output=True,
            ).returncode == 0
        print(json.dumps({'create_timeout_then_late_creation': 'recovered',
                          'foreign_active_unlabelled': 'preserved'}))
    finally:
        proxy.shutdown()
        proxy.server_close()
        thread.join()
        Path(sockpath).unlink(missing_ok=True)
        for name in names:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True)
        for name in (foreign, active):
            subprocess.run(['docker', 'network', 'rm', name], capture_output=True)


def test_visual_caption_is_staged_without_raw_images(tmp_path):
    (tmp_path / "transcript.md").write_text("[u1 | 0–1s] text")
    (tmp_path / "input.json").write_text('{"visual_enhancement":true}')
    (tmp_path / "visual/frames").mkdir(parents=True)
    (tmp_path / "visual/frames/frame-000001.jpg").write_bytes(b"private-image")
    (tmp_path / "visual/observations.jsonl").write_text('{"frame_id":"frame-000001"}\n')
    stage = task_container.stage_inputs(tmp_path)
    assert json.loads((stage / "input.json").read_text())["visual_enhancement"] is True
    assert (stage / "visual/observations.jsonl").read_text() == '{"frame_id":"frame-000001"}\n'
    assert not (stage / "visual/frames").exists()


@pytest.mark.parametrize(
    "inspection,style", [(False, False), (False, True), (True, False), (True, True)],
)
def test_stage_inputs_keeps_finishing_options(tmp_path, inspection, style):
    (tmp_path / "transcript.md").write_text("synthetic")
    (tmp_path / "input.json").write_text(json.dumps({
        "report_inspection": inspection, "style_edit": style}))
    stage = task_container.stage_inputs(tmp_path)
    saved = json.loads((stage / "input.json").read_text())
    assert saved["report_inspection"] is inspection
    assert saved["style_edit"] is style


def test_stage_inputs_supplies_task_description_to_inspection(tmp_path):
    (tmp_path / "transcript.md").write_text("synthetic")
    (tmp_path / "input.json").write_text(json.dumps({"description": "视频简介"}))
    stage = task_container.stage_inputs(tmp_path)
    info = json.loads((stage / "download/source.info.json").read_text())
    assert info["description"] == "视频简介"


@docker_test
@pytest.mark.parametrize("has_routing", [False, True])
def test_real_docker_style_source_lookup_edit_and_usage(
    inputs, tmp_path, monkeypatch, has_routing, fixture_host
):
    from test_style_edit import test_real_pi_edit_session_with_source_lookup_and_usage

    test_real_pi_edit_session_with_source_lookup_and_usage(
        tmp_path, monkeypatch, has_routing, isolation="docker", docker_host=fixture_host,
    )
    assert not (tmp_path / "run/.style-config").exists()
    assert_scope_empty()


def _next_route_probe():
    return """
import hashlib, os, sys, json, httpx
from pathlib import Path
from video_report_agent.report_runtime.container import main

def offline(self,request,**kwargs):
    assert hashlib.sha256(request.headers["Authorization"].encode()).hexdigest() == %r
    assert os.getuid() and not os.access('/',os.W_OK)
    private = {'OPENAI_API_KEY','SMTP_PASSWORD','ADMIN_TOKEN','DASHSCOPE_API_KEY'}
    assert not private.intersection(os.environ)
    forbidden = ['/var/run/docker.sock','/app/runs/auth.sqlite3','/pi-config','/workspace/neighbor']
    assert not any(Path(s).exists() for s in forbidden)
    text='<h1>演示</h1><p data-source-units="unit-000001">合成文字</p>'
    return httpx.Response(200,request=request,json=dict(
        model="example", choices=[dict(message=dict(content=text),finish_reason="stop")],
        usage=dict(prompt_tokens=30,completion_tokens=10)))
httpx.Client.send=offline
sys.exit(main())
""" % hashlib.sha256(b"Bearer TEST_ONLY_CHAT").hexdigest()


def test_next_route_probe_keeps_credentials_out_of_command(tmp_path, monkeypatch):
    monkeypatch.setattr(task_container, "require_cleaner", lambda scope: None)
    monkeypatch.delenv("PI_TASK_RUNS_VOLUME", raising=False)
    (tmp_path / "input.json").write_text("{}")
    cmd = task_container.launch_command(
        tmp_path, tmp_path, [sys.executable, "-c", _next_route_probe()],
        time.monotonic() + 60, next_task=True,
    )
    assert not any("TEST_ONLY_CHAT" in arg or "DO_NOT_FORWARD" in arg for arg in cmd)


@docker_test
def test_next_task_container_keeps_only_the_active_route(inputs, monkeypatch):
    from video_report_agent.report_runtime import config, container

    run, _ = inputs
    from next_fixtures import change
    change(config.CHAT,"example",base_url="https://fixture.invalid/v1",api_key="TEST_ONLY_CHAT",api_key_env="")
    monkeypatch.setenv("OPENAI_API_KEY", "DO_NOT_FORWARD")
    monkeypatch.setenv("VREPORT_TASK_ISOLATION", "docker")
    (run / "transcript.md").write_text("[unit-000001 | 0.000–1.000s] 合成文字")
    meta = dict(
        report_mode="brief",
        report_inspection=True,
        model_selection=config.selection("example", "low", provider=config.CHAT),
        next_runtime=config.settings(provider=config.CHAT,model="example", public=True),
    )
    (run / "input.json").write_text(json.dumps(meta))
    code = _next_route_probe()

    def launch(stage, config, command, deadline, **kw):
        assert command[-1] == "video_report_agent.report_runtime.container"
        cmd = task_container.launch_command(stage, config, [command[0], "-c", code], deadline, **kw)
        assert not any("TEST_ONLY_CHAT" in arg or "DO_NOT_FORWARD" in arg for arg in cmd)
        assert "--memory" in cmd and "--cpus" in cmd
        return cmd

    monkeypatch.setattr(container, "launch_command", launch)
    session = container.run_isolated(run, meta, None)
    assert len(session.calls) == 1
    assert "合成文字" in (run / "report.html").read_text()
    assert (run / "next/inspection.json").exists()
    assert not (run / ".next-job").exists()
    assert not any(b"TEST_ONLY_CHAT" in p.read_bytes() for p in run.rglob("*") if p.is_file())


@pytest.mark.parametrize("next_task", [True, False])
def test_proxy_allowlist(tmp_path, monkeypatch, next_task):
    monkeypatch.setattr(task_container, "require_cleaner", lambda scope: None)
    monkeypatch.delenv("PI_TASK_RUNS_VOLUME", raising=False)
    (tmp_path / "input.json").write_text("{}")
    for key in task_container.PROXY_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("ADMIN_TOKEN", "private-test")
    probe = "import os,json; print(json.dumps(dict(os.environ)))"
    cmd = task_container.launch_command(
        tmp_path, tmp_path, [sys.executable, "-c", probe], time.monotonic()+60,
        next_task=next_task,
    )
    assert [cmd[i+1] for i, v in enumerate(cmd) if v == "--env"] == ["HTTPS_PROXY", "NO_PROXY"]
    assert "proxy.test" not in str(cmd)
    # Run only the environment bootstrap, skipping Pi's config copy.
    start = cmd.index("-I")
    env = json.loads(subprocess.check_output([sys.executable, *cmd[start:start+4], *cmd[-3:]]))
    assert env["HTTPS_PROXY"] == "http://proxy.test:3128"
    assert env["NO_PROXY"] == "localhost"
    assert "ADMIN_TOKEN" not in env
    assert ("PI_CODING_AGENT_DIR" in env) != next_task


@docker_test
@pytest.mark.parametrize("recover", [True, False])
def test_next_isolated_original_recovery_and_layout_outage(inputs, monkeypatch, recover):
    """Real stage, subprocess, handoff and cleanup. No upload or paid provider."""
    from video_report_agent.failures import MissingOriginalEvidence
    from video_report_agent.report_runtime import config, container

    run, _ = inputs
    video = run / "sample.mp4"
    video.write_bytes(b"synthetic")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-only")
    meta = dict(
        report_mode="standard",
        model_selection=config.selection(ASTRA, "low", provider=config.RESPONSES),
        next_runtime=dict(
            strategy="agent", terms=False, verify=False, public=True,
            route_ref=config.profile(config.RESPONSES,ASTRA).reference(),
            original=True, original_consent="upload", check_layout=True, max_calls=6,
        ),
    )
    (run / "input.json").write_text(json.dumps(meta))
    code = r'''
import httpx, sys
from video_report_agent.report_runtime import container, providers
from video_report_agent.report_runtime.playback import Movie
Movie.open = lambda path: Movie(path, 20, 640, 360)
turn = 0
def backend(model, effort, prompt, media, limit):
    global turn
    turn += 1
    if not media:
        raise httpx.ReadTimeout("synthetic")
    frames = [5.1] if sys.argv[1] == "True" and turn > 1 else []
    read = dict(status="ok", start=0, end=20, frames=frames, audio_start=0, audio=[])
    text = '<h1>试验</h1><p data-source-units="5">试车</p><h2>过程</h2>'
    text += ('<p data-source-units="5">' + "变化" * 95 + '</p>') * 3
    return dict(model=model, status="completed", video_reads=[read],
                text=text if turn == 1 else '{"action":"submit"}')
providers.bind = lambda *a: backend
sys.exit(container.main())
'''

    def launch(stage, config, command, deadline, **kw):
        cmd = [command[0], "-c", code, str(recover)]
        return task_container.launch_command(stage, config, cmd, deadline, **kw)

    monkeypatch.setattr(container, "launch_command", launch)
    if recover:
        result = container.run_isolated(run, meta, video)
        assert result.stages[-1]["status"] == "kept_submission"
        assert "试车" in (run / "report.html").read_text()
        assert (run / "next/draft.txt").exists()
        assert not list((run / "next").glob("evidence-*.txt"))
    else:
        with pytest.raises(MissingOriginalEvidence, match="画面"):
            container.run_isolated(run, meta, video)
        assert "试车" in (run / "next/evidence-first.txt").read_text()
        assert not (run / "report.html").exists()
    assert not (run / ".next-job").exists()
    receipt = json.loads((run / "next/receipt.json").read_text())
    assert len(receipt["calls"]) == 3


@docker_test
def test_next_client_video_isolation_and_retry(inputs, monkeypatch):
    """Real worker, media decoder, staged input, handoff and trace. All HTTP intercepted."""
    from video_report_agent.report_runtime import config, container

    run, _ = inputs
    video = run / "sample.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25",
        "-f", "lavfi", "-i", "sine=sample_rate=44100", "-t", "8",
        "-c:v", "libx264", "-c:a", "aac", video,
    ], check=True)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-only")
    meta = dict(
        report_mode="standard",
        model_selection=config.selection(ASTRA, "low", provider=config.RESPONSES),
        next_runtime=dict(
            strategy="agent", terms=False, verify=False, public=True,
            route_ref=config.profile(config.RESPONSES,ASTRA).reference(),
            original=True, original_consent="playback", video_execution="client", max_calls=2,
        ),
    )
    (run / "input.json").write_text(json.dumps(meta))
    code = r'''
import httpx, json, sys
from video_report_agent.report_runtime import container, config
bodies=[]
async def send(client, request, **kw):
    assert request.url.path == "/v1/responses"
    body = json.loads(request.content)
    assert body["tools"] == [{"type":"video_read","execution":"client"}]
    bodies.append(body)
    if len(bodies)==1:
        output=[dict(type="video_read_call", execution="client", video_id="source", id="vrc_test",
            call_id="clip", status="completed", start_seconds=5, end_seconds=6,
            modalities=["audio","frames"], frames=dict(fps=1))]
    elif len(bodies)==2:
        raise httpx.ReadError("mock interrupted response")
    else:
        assert bodies[1] == body
        read=body["input"][-1]["output"]
        assert read["frames"][0]["image_url"].startswith("data:image/jpeg;base64,")
        assert read["audio"]["audio_url"].startswith("data:audio/mp4;base64,")
        text='<h1>灯光</h1><p data-source-units="5">灯亮起。</p>'
        output=[dict(type="message",content=[dict(type="output_text",text=text)])]
    data=dict(model=body["model"], status="completed", output=output,
              usage=dict(input_tokens=40,output_tokens=10))
    return httpx.Response(200, request=request,
        text="data: "+json.dumps(dict(type="response.completed",response=data))+"\n\n")
httpx.AsyncClient.send = send
sys.exit(container.main())
'''

    def launch(stage, config, command, deadline, **kw):
        cmd = [command[0], "-c", code]
        return task_container.launch_command(stage, config, cmd, deadline, **kw)

    monkeypatch.setattr(container, "launch_command", launch)
    result = container.run_isolated(run, meta, video)
    assert len(result.calls) == 3 and result.calls[2]["retry_of"] == 2
    assert "灯亮起" in (run / "report.html").read_text()
    receipt = json.loads((run / "next/receipt.json").read_text())
    assert receipt["playback"]["audio_seconds"] == 1
    assert receipt["video_budget"]["turns_used"] == 1
    assert "video_read" in (run / "run.trace.jsonl").read_text()
    assert not list(run.glob(".next-job*"))


def test_staged_attribution_does_not_expose_private_metadata(tmp_path):
    (tmp_path / "transcript.md").write_text("synthetic")
    attribution = "示例平台；作者；《合成标题》；https://example.org/source"
    (tmp_path / "input.json").write_text(json.dumps({
        "attribution": attribution, "private": "local-only",
    }))
    stage = task_container.stage_inputs(tmp_path)
    assert json.loads((stage / "input.json").read_text()) == {"attribution": attribution}
