"""Explicit opt-in generators. No judge prompts, labels or reference answers cross this boundary."""

import asyncio
import json
import shutil
import subprocess
import time

from ..pi import SKILL, PiRunner
from ..usage import call_costs
from .judge import load, save
from .scratch import scratch_env


def frozen_visual(material):
    """Only credit observations that both local and isolated Pi can actually read."""
    old = material / "visual-observations.jsonl"
    current = material / "visual/observations.jsonl"
    ocr = material / "ocr.jsonl"
    if ocr.is_file() and ocr.read_text().strip():
        raise ValueError("冻结 OCR 旁证不能作为 Pi 的独立输入，请提供已融合的转写")
    if old.is_file() and old.read_text().strip() and current.is_file():
        raise ValueError("冻结画面描述存在两份来源")
    path = current if current.is_file() else old
    enabled = load(material / "input.json").get("visual_enhancement")
    if enabled:
        if not path.is_file():
            raise ValueError("缺少已启用的冻结画面描述")
        return path
    if path.is_file() and path.read_text().strip():
        raise ValueError("冻结输入未启用画面描述")
    return None


def produce(v, root, folder, row, adapter, video):
    spec = v["generate"]
    settings = row["settings"]
    run = folder / "generated"
    run.mkdir()
    start = time.monotonic()
    metrics = row["generation"]
    metrics["status"] = "failed"
    try:
        if spec["type"] == "pi":
            material = root / spec["material"]
            if visual := frozen_visual(material):
                (run / "visual").mkdir()
                shutil.copyfile(visual, run / "visual/observations.jsonl")
            for name in ("transcript.md", "input.json", "download/source.info.json"):
                path = material / name
                if path.is_file():
                    (run / name).parent.mkdir(exist_ok=True)
                    shutil.copyfile(path, run / name)
            skill = root / spec["skill_dir"] if "skill_dir" in spec else SKILL
            settings["skill"] = str(skill.resolve())
            if (material / "transcript.corrected.md").is_file():
                shutil.copyfile(material / "transcript.corrected.md", run / "transcript.md")
            # Never enable live term search on a frozen transcript.
            meta = load(run / "input.json")
            meta["term_correction"] = False
            save(run / "input.json", meta)
            runner = PiRunner(
                provider=settings["provider"],
                model=settings["model"],
                thinking=settings["thinking"],
                review=settings.get("review", False),
                skill_dir=skill,
            )
            asyncio.run(runner.run(run))
            metrics["usage"] = call_costs(run, {"transcript_reused_from": row["case"]}, None)
        else:
            # The program is selected by the operator, never embedded in a data set.
            payload = {
                "video": str(video),
                "output": str(run),
                "type": spec["type"],
                "settings": settings,
            }
            with scratch_env(folder) as env:
                result = subprocess.run(
                    [str(adapter)],
                    input=json.dumps(payload),
                    text=True,
                    cwd=run,
                    env=env,
                    capture_output=True,
                    timeout=1800,
                )
            if result.returncode:
                raise RuntimeError(f"视频适配器异常退出 {result.returncode}")
            receipt = load(run / "generation.json")
            if receipt["status"] != "complete":
                raise ValueError("适配器未完成")
            if any(
                k in settings and settings[k] != value
                for k, value in receipt.get("actual_settings", {}).items()
            ):
                raise ValueError("适配器实际设置与声明不一致")
            if spec["type"] == "pipeline" and not (run / "transcript.md").is_file():
                raise ValueError("传统链路缺少实际转写")
            for key in ("usage", "generation_seconds", "actual_settings", "preprocess_seconds"):
                if key in receipt:
                    metrics[key] = receipt[key]
        if not (run / "report.html").is_file():
            raise ValueError("没有产出报告")
        metrics["status"] = "complete"
        return run
    finally:
        metrics["total_seconds"] = round(time.monotonic() - start, 3)
        if spec["type"] == "pi":
            metrics["generation_seconds"] = metrics["total_seconds"]
        save(folder / "generation.json", metrics)
