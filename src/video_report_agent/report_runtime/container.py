"""Run only the Next author in a bounded task container, using the common supervisor."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from ..failures import MissingOriginalEvidence, RequestDeadline, UnintelligibleContent
from ..report_content import _read_video_description
from ..storage import RUN_TIMEOUT_SECONDS
from ..task_container import IMAGE_PYTHON, launch_command, wait_for_cleanup
from . import UNVERIFIED, config, scope
from .bridge import NativeFailure, generate_report, validate_route
from .playback import InvalidMovie


def isolated():
    mode = os.getenv("VREPORT_TASK_ISOLATION", "local")
    if mode not in ("local", "docker"):
        raise ValueError("VREPORT_TASK_ISOLATION 仅支持 local 或 docker")
    return mode == "docker"


def task_settings(metadata):
    # Never transfer the application environment, private profiles or a login directory.
    provider = metadata["model_selection"]["provider"]
    if provider == config.CODEX:
        raise ValueError("订阅登录态仅在本地使用，不能交给任务容器")
    options = metadata["next_runtime"]
    config.credential(provider)
    route = scope.current()
    if route is None or route.reference() != options.get("route_ref"):
        raise ValueError("任务模型配置已改变")
    values = scope.worker_env()
    if options.get("term_search"):
        values["VREPORT_TERM_SEARCH"] = os.getenv("VREPORT_TERM_SEARCH", "")
    return values


def recover_stage(run):
    """Called after supervisor cleanup, including cancellation and worker death."""
    stage = run / ".next-job"
    if not stage.is_dir() or stage.is_symlink():
        return
    source = stage / "next"
    target = run / "next"
    if source.is_dir() and not source.is_symlink() and not target.is_symlink():
        target.mkdir(exist_ok=True)
        for name in (
            "receipt.json",
            "observations.json",
            "before-check.txt",
            *UNVERIFIED,
            "draft.txt",
            "final.txt",
            "inspection.json",
        ):
            path = source / name
            if not path.is_symlink() and path.is_file():
                path.replace(target / name)
    shutil.rmtree(stage)
    (run / ".next-controller.json").unlink(missing_ok=True)


def reconcile_stage(run):
    """Called only after the queue lock is held and the worker is known to have exited."""
    from ..task_cleaner import docker

    stage = run / ".next-job"
    if run.is_symlink() or not stage.is_dir() or stage.is_symlink():
        return False
    marker = run / "task-supervisor.pid"
    if marker.exists():
        try:
            done = run / "task-cleanup.json"
            if not (done.is_file() and json.loads(done.read_text()).get("cleaned") is True):
                owner = json.loads((run / ".next-controller.json").read_text())
                name = owner["name"]
                if owner["scope"] != os.getenv("PI_TASK_SCOPE", "video-report") or not re.fullmatch(
                    r"video-report-task-[a-f0-9]{32}", name
                ):
                    return False
                # The daemon can finish a timed-out create after the client exits.
                # Leave all mounted data in place while the cleaner owns a live task.
                if time.time() - owner["created"] < 60:
                    return False
                for kind in ("container", "network"):
                    options = ["--all"] if kind == "container" else []
                    rows = docker(
                        kind,
                        "ls",
                        *options,
                        "-q",
                        "--filter",
                        "label=video-report.task-id=" + name,
                        "--filter",
                        "label=video-report.scope=" + owner["scope"],
                    )
                    if rows.stdout.strip():
                        return False
            marker.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return False
    recover_stage(run)
    return True


def run_isolated(run, metadata, video):
    if scope.current() is None:
        chosen = metadata["model_selection"]
        with scope.bind(config.profile(chosen["provider"], chosen["model"])):
            return run_isolated(run, metadata, video)
    validate_route(metadata)
    deadline = float(
        os.getenv("VIDEO_REPORT_RUN_DEADLINE", time.monotonic() + RUN_TIMEOUT_SECONDS)
    )
    settings = task_settings(metadata)
    stage = run / ".next-job"
    stage.mkdir(mode=0o700)
    marker = run / "task-supervisor.pid"
    try:
        # All links are to ordinary files in this run. Stream the secrets over stdin.
        for name in ("model-attempts.jsonl", "run.trace.jsonl"):
            (run / name).touch()
            os.link(run / name, stage / name)
        if not metadata["next_runtime"].get("original"):
            shutil.copyfile(run / "transcript.md", stage / "transcript.md")
        if video:
            if video.is_symlink() or not video.resolve().is_relative_to(run.resolve()):
                raise ValueError("任务视频路径无效")
            os.link(video, stage / "source.mp4")
        safe = {
            k: metadata[k]
            for k in (
                "next_runtime",
                "model_selection",
                "report_mode",
                "report_inspection",
                "title",
                "attribution",
            )
            if k in metadata
        }
        safe["description"] = _read_video_description(run) or ""
        (stage / "input.json").write_text(json.dumps(safe))
        if (run / "cancel.requested").exists():
            raise NativeFailure("任务已取消")
        command = launch_command(
            stage,
            run / ".next-control",
            [IMAGE_PYTHON, "-m", "video_report_agent.report_runtime.container"],
            deadline,
            next_task=True,
        )
        (run / "task-cleanup.json").unlink(missing_ok=True)
        (run / ".next-controller.json").write_text(
            json.dumps(
                dict(
                    name=command[command.index("--name") + 1],
                    scope=os.getenv("PI_TASK_SCOPE", "video-report"),
                    created=time.time(),
                )
            )
        )
        marker.write_text("pending")
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, start_new_session=True)
        except OSError:
            marker.unlink(missing_ok=True)
            raise
        marker.write_text(str(process.pid))
        expires = time.time() + max(0, deadline - time.monotonic())
        process.communicate(json.dumps([settings, expires]).encode())
        wait_for_cleanup(run)
        for phase in RequestDeadline.phases:
            if (stage / f"deadline-{phase}").is_file():
                raise RequestDeadline(phase)
        if (stage / "deadline").is_file():
            raise RequestDeadline()
        if (stage / "unintelligible").is_file():
            raise UnintelligibleContent()
        for channel in MissingOriginalEvidence.channels:
            if (stage / f"missing-{channel}").is_file():
                raise MissingOriginalEvidence(channel)
        if (stage / "invalid-movie").is_file():
            from ..ingest import UrlIngestError

            raise UrlIngestError("ORIGINAL_VIDEO_INVALID", "原片需要对齐的画面和原声。")
        result = stage / "report.html"
        if process.returncode or not result.is_file() or result.is_symlink():
            from .attempts import recorded_failure_category

            category = recorded_failure_category(stage)
            detail = f"（{category}）" if category else ""
            raise NativeFailure(
                f"Next 隔离任务未正常交付{detail}", failure_category=category
            )
        receipt = json.loads((stage / "next/receipt.json").read_text())
        if receipt.get("status") != "ok":
            from .attempts import recorded_failure_category

            category = recorded_failure_category(stage)
            detail = f"（{category}）" if category else ""
            raise NativeFailure(
                f"Next 隔离任务没有完成回执{detail}", failure_category=category
            )
        result.replace(run / "report.html")
        return SimpleNamespace(calls=receipt["calls"], stages=receipt["stages"])
    finally:
        if not marker.exists():
            recover_stage(run)


def main():
    from ..ingest import UrlIngestError

    root = Path.cwd()
    settings, expires = json.load(sys.stdin)
    os.environ.update(settings)
    os.environ["VIDEO_REPORT_RUN_DEADLINE"] = str(time.monotonic() + expires - time.time())
    Path.home().mkdir(exist_ok=True)
    video = root / "source.mp4"
    try:
        generate_report(
            root, json.loads((root / "input.json").read_text()), video if video.exists() else None
        )
    except RequestDeadline as exc:
        marker = f"deadline-{exc.phase}" if exc.phase in RequestDeadline.phases else "deadline"
        (root / marker).touch()
        return 1
    except MissingOriginalEvidence as exc:
        (root / f"missing-{exc.missing}").touch()
        return 1
    except UnintelligibleContent:
        (root / "unintelligible").touch()
        return 1
    except (InvalidMovie, UrlIngestError):
        (root / "invalid-movie").touch()
        return 1
    except Exception:
        # The receipt and trace have sanitized failure categories.
        from .attempts import FAILURE_CATEGORIES, recorded_failure_category

        category = recorded_failure_category(root)
        if category in FAILURE_CATEGORIES:
            try:
                (root / "failure-category").write_text(category, encoding="utf-8")
            except OSError:
                pass
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
