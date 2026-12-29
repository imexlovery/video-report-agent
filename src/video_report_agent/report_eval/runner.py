"""One render per generated sample, one independent answer per review round."""

import re
import time

from ..diagram import diagrams_enabled
from .browser import inspect, render
from .focus import run_focus
from .judge import CHECKS, grade, load, material, references, request, save


def record_settings(case, variant, run):
    """Check claims against historical records before treating columns as peers."""
    meta = load(run / "input.json") if (run / "input.json").exists() else {}
    video_id = meta.get("video_id")
    if video_id:
        if case.setdefault("video_id", video_id) != video_id:
            raise ValueError("报告元数据与案例视频标识不符")
    settings = variant.setdefault("settings", {})

    def confirm(key, value):
        if value is not None and settings.setdefault(key, value) != value:
            raise ValueError("清单与实际设置不符 " + key)

    if meta:
        options = meta.get("next_runtime")
        if options:
            confirm(
                "diagrams",
                options.get("strategy") == "agent"
                and meta.get("report_mode") != "brief"
                and options.get("diagrams") is True,
            )
        else:
            confirm("diagrams", diagrams_enabled(meta))
        confirm("visual_enhancement", meta.get("visual_enhancement", False))
        drawing = meta.get("diagram_model_selection") or {}
        if drawing and not options and diagrams_enabled(meta):
            confirm(
                "drawing",
                {k: drawing[k] for k in ("model", "thinking", "provider") if k in drawing},
            )
    if "generate" in variant:
        if variant["generate"]["type"] == "pi":
            confirm("term_correction", False)
        return
    if meta:
        confirm("term_correction", meta.get("term_correction", False))
        confirm("review", meta.get("report_inspection"))
        confirm("style_edit", meta.get("style_edit"))
    if (run / "evaluation.json").exists():
        historical = load(run / "evaluation.json")
        for key in ("provider", "model", "thinking", "review"):
            confirm(key, historical.get("settings", {}).get(key, historical.get(key)))


def evaluate(case, root, out, profile, rounds, generate=False, adapter=None):
    case_dir = out / case["folder"]
    case_dir.mkdir()
    ref = references(case, root)
    results = []
    for i, v in enumerate(case["variants"], 1):
        folder = case_dir / str(i)
        folder.mkdir()
        row = dict(
            case=case["id"],
            variant=v["name"],
            repeat=v.get("repeat", 1),
            axis=case.get("axis", "fixed"),
            folder=str(folder.relative_to(out)),
            settings=v.setdefault("settings", {}),
            checkpoints=case.get("checkpoints", []),
            generation={
                k: v[k]
                for k in ("generation_seconds", "total_seconds", "usage", "status")
                if k in v
            },
            reviews=[],
            errors=[],
            rules=[],
        )
        results.append(row)
        try:
            if "generate" in v:
                if not generate:
                    raise ValueError("需要显式 --generate")
                from .generate import produce

                run = produce(
                    v, root, folder, row, adapter, (root / case.get("video", "")).resolve()
                )
            else:
                run = (root / v["run"]).resolve()
            if v.get("status", "complete") != "complete":
                raise ValueError("生成未完成")
            report = run if run.is_file() else run / "report.html"
            run = report.parent
            if not report.is_file():
                raise ValueError("找不到报告")
            record_settings(case, v, run)
            row["video_id"] = case.get("video_id")
            source = material(run)
            if v.get("native") or v.get("generate", {}).get("type") == "native":
                source.update(actual={}, transcript="")
            row["times"] = dict(
                re.findall(r"^\[([^\s|]+)\s*\|\s*([^\]]+)\]", source["transcript"], re.M)
            )
            row.update(mode=source["mode"], report=str(report), has_input=bool(source["actual"]))
            if (run / "evaluation.json").exists():
                historical = load(run / "evaluation.json")
                for key in ("generation_seconds", "usage", "status"):
                    if key in historical:
                        row["generation"].setdefault(key, historical[key])
                if historical.get("status", "complete") != "complete":
                    row["generation"]["status"] = historical["status"]
                if row["generation"].get("status", "complete") != "complete":
                    raise ValueError("历史生成未完成")
            save(folder / "input.json", source)
            if row["axis"] == "fixed" and i > 1 and (case_dir / "1/input.json").exists():
                if load(case_dir / "1/input.json") != source:
                    raise ValueError("生成后实际输入不同，不能作固定输入对比")
            start = time.monotonic()
            data = render(report, folder)
            row["render_seconds"] = round(time.monotonic() - start, 2)
            save(folder / "render.json", data)
            row["rules"] = inspect(data, source["actual"], source["mode"])
            req = request(data, source, case, ref)
            save(folder / "request.json", req)
            row["candidates"] = req["candidates"]
            row["shots"] = data["shots"]
            row["blocks"] = data["blocks"]
            row["titles"] = req["checks"]
            row["title"] = data["blocks"].get("b1", {}).get("text", "")[:90]
            row["na"] = []
            if not source["actual"]:
                row["na"] += list(set(CHECKS) - set(req["checks"]))
            for kind in ("diagram", "relation"):
                if not any(k.startswith(kind + ".") for k in req["checks"]):
                    row["na"].append(kind)
            focus = profile and profile["provider"] == "ollama"
            row["scope"] = (
                "focus"
                if focus and v.get("probes")
                else ("browser" if focus or not profile else "full")
            )
            row["expected_rounds"] = rounds if row["scope"] != "browser" else 1
            for n in range(row["expected_rounds"]):
                dest = folder / f"review-{n + 1}"
                dest.mkdir()
                quality = None
                try:
                    if row["scope"] == "focus":
                        rows, errors, receipt = run_focus(
                            v["probes"], data, req, dest, folder, profile["model"], n
                        )
                    else:
                        rows, errors, receipt, quality = grade(
                            req, dest, folder, None if focus else profile, ref[0]
                        )
                except Exception as exc:
                    path = dest / "receipt.json"
                    rows, errors, receipt = [], [str(exc)], load(path) if path.is_file() else {}
                review = dict(round=n + 1, checks=rows, errors=errors, receipt=receipt)
                if quality:
                    review["quality"] = quality
                row["reviews"].append(review)
                save(dest / "review.json", review)
                print(case["id"], v["name"], n + 1, "errors", errors, flush=True)
        except Exception as exc:
            row["errors"].append(f"{type(exc).__name__}: {str(exc)[:320]}")
            print(case["id"], v["name"], row["errors"], flush=True)
        save(folder / "sample.json", row)
    return results
