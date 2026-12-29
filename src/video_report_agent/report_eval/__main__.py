"""Review a saved run or an experiment manifest. Default: browser only."""

import argparse
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .calibration import calibrate, complete_review, stability
from .judge import ROOT, FullAnswer, load, material, references, save
from .reliability import mark_pairs, reliability
from .runner import evaluate, record_settings


def import_results(paths):
    grouped = {}
    for label, path in paths:
        path = Path(path).resolve()
        for row in load(path / "results.json" if path.is_dir() else path):
            root = path if path.is_dir() else path.parent
            name = row["case"]
            c = grouped.setdefault(name, dict(id=name, variants=[]))
            v = dict(
                name=label + "/" + row["variant"],
                run=str(root / row["run"]),
                repeat=row.get("repeat", 1),
                status=row["status"],
                settings={k: row[k] for k in ("provider", "model", "thinking") if k in row},
            )
            for k in ("generation_seconds", "usage"):
                if k in row:
                    v[k] = row[k]
            c["variants"].append(v)
    return {"cases": list(grouped.values())}


def normalize(spec, root, generate=False, adapter=None):
    ids = set()
    if not spec["cases"]:
        raise ValueError("没有案例")
    for i, c in enumerate(spec["cases"], 1):
        if c["id"] in ids:
            raise ValueError("重复的案例 ID")
        ids.add(c["id"])
        c["folder"] = f"case-{i}"
        if "variants" not in c:
            c["variants"] = [
                dict(name=c.get("variant", "saved"), run=c["run"], repeat=c.get("repeat", 1))
            ]
            if c.get("checkpoints"):
                base = root / c["run"]
                c.setdefault("reference", str((base.parent if base.is_file() else base)
                                               / "transcript.md"))
        if not c["variants"]:
            raise ValueError("缺少报告")
        axis = c.get("axis", "fixed")
        if axis not in ("fixed", "video"):
            raise ValueError("axis 必须是 fixed 或 video")
        if axis == "video" and not (c.get("video_id") and c.get("checkpoints")):
            raise ValueError("跨输入比较须给出同一视频标识和参考事实")
        references(c, root)
        seen = set()
        baseline = None
        for v in c["variants"]:
            key = v["name"], v.get("repeat", 1)
            if not key[0] or not isinstance(key[1], int) or key[1] < 1 or key in seen:
                raise ValueError("缺失或重复的方案与轮次")
            seen.add(key)
            if "generate" in v and v["generate"].get("type") == "pi":
                from ..pi import SKILL

                settings = v.setdefault("settings", {})
                skill = v["generate"].get("skill_dir", SKILL)
                settings["skill"] = str((root / skill).resolve())
                settings.setdefault("review", False)
            if ("run" in v) == ("generate" in v):
                raise ValueError("须选已有报告或生成一种")
            if v.get("native") and axis != "video":
                raise ValueError("原生输入须用 video 基准")
            if v.get("video_id", c.get("video_id")) != c.get("video_id"):
                raise ValueError("视频来源不一致")
            if "generate" in v:
                if not generate:
                    raise ValueError("清单包含生成任务，请确认后显式加 --generate")
                g = v["generate"]
                if g["type"] == "pi":
                    run = root / g["material"]
                    if not (run / "transcript.md").is_file():
                        raise ValueError("缺少冻结转写")
                    from .generate import frozen_visual

                    frozen_visual(run)
                    if not all(
                        v.get("settings", {}).get(k) for k in ("provider", "model", "thinking")
                    ):
                        raise ValueError("Pi 需固定 provider、model 和 thinking")
                elif g["type"] in ("native", "pipeline"):
                    if axis != "video" or not adapter or not adapter.is_file():
                        raise ValueError("视频生成需要 video 基准和显式 --adapter")
                    if not (root / c["video"]).is_file():
                        raise ValueError("视频文件不存在")
                    continue
                else:
                    raise ValueError("未知生成类型")
            else:
                run = root / v["run"]
                if run.is_file():
                    run = run.parent
                if v.get("status", "complete") != "complete" or not run.is_dir():
                    continue
            record_settings(c, v, run)
            if axis == "fixed" and len(c["variants"]) > 1:
                snapshot = material(run)
                if not snapshot["transcript"].strip():
                    raise ValueError("对比缺少冻结转写")
                if baseline is not None and snapshot != baseline:
                    raise ValueError(f"{c['id']} 实际输入或模式不同，请使用共同视频基准")
                baseline = snapshot
        if c.get("vary"):
            settings = [v.get("settings", {}) for v in c["variants"]]
            for k in set().union(*settings) - set(c["vary"]):
                if any(k not in s or s[k] != settings[0][k] for s in settings):
                    raise ValueError("非实验变量不一致 " + k)
    return spec


def planned_samples(spec):
    return [
        (c["id"], v["name"], v.get("repeat", 1))
        for c in spec["cases"] for v in c["variants"]
    ]


def export(out, expected=None):
    rows = load(out / "results.json")
    path = out / "expected.json"
    if expected:
        labels = load(expected)
        if not isinstance(labels, list) or not labels:
            raise ValueError("预设应是非空数组")
        if expected.resolve() != path:
            save(path, labels)
    labels = load(path) if path.exists() else []
    mark_pairs(rows)
    report = dict(
        reliability=reliability(rows),
        version=2,
        profile=load(out / "profile.json"),
        rows=rows,
        calibration=calibrate(rows, labels),
        stability=stability(rows),
    )
    save(out / "summary.json", report)
    template = (ROOT / "index.html").read_text()
    payload = json.dumps(report, ensure_ascii=False).replace("<", r"\u003c")
    (out / "index.html").write_text(template.replace("/*RESULTS*/", payload), encoding="utf-8")
    print(out / "index.html", report["calibration"]["counts"])
    if any(r["errors"] or any(a["errors"] for a in r["reviews"]) for r in rows):
        return 2
    samples = {(r["case"], r["variant"], r["repeat"]) for r in rows}
    manifest = out / "manifest.json"
    if manifest.is_file():
        planned = planned_samples(load(manifest))
        if len(planned) != len(rows) or samples != set(planned):
            print("评审结果与计划案例、方案或轮次不一致", file=sys.stderr)
            return 1
    if not rows or len(samples) != len(rows) or any(
        not row["reviews"] or any(not complete_review(row, a) for a in row["reviews"])
        for row in rows
    ):
        return 1
    if labels:
        return int(any(e["category"] != "match" for e in report["calibration"]["items"]))
    return int(
        any(
            r["scope"] != "full"
            or not r["has_input"]
            or any(f["status"] != "pass" for a in r["reviews"] for f in r["rules"] + a["checks"])
            for r in rows
        )
    )


def execute(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["summarize"]:
        from .benchmark import summarize

        return summarize(argv[1:])
    p = argparse.ArgumentParser(
        description=__doc__, epilog="离线实验汇总见 report-eval summarize -h"
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--run", type=Path, help="目录或 HTML 文件")
    src.add_argument("--manifest", type=Path)
    src.add_argument("--results", action="append", metavar="LABEL=DIR")
    src.add_argument("--export", type=Path, help="只更新展示和校准统计")
    p.add_argument("--case", action="append")
    p.add_argument("--output", type=Path)
    p.add_argument("--expected", type=Path)
    p.add_argument("--rounds", type=int, default=1)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--judge", metavar="PROVIDER/MODEL", help="Pi 全文评审或 ollama/本机定向模型")
    p.add_argument("--effort", choices=["low", "medium", "high"], default="medium")
    p.add_argument("--generate", action="store_true")
    p.add_argument("--adapter", type=Path)
    a = p.parse_args(argv)
    if a.export:
        return export(a.export.resolve(), a.expected)
    labels = None
    if a.expected:
        labels = load(a.expected)
        if not isinstance(labels, list) or not labels:
            raise ValueError("预设应是非空数组")
        calibrate([], labels)
    if a.rounds < 1 or a.workers < 1:
        p.error("轮次和并发数至少为 1")
    root = Path.cwd()
    if a.run:
        spec = {"cases": [dict(id="report", run=str(a.run.resolve()))]}
    elif a.results:
        spec = import_results([x.split("=", 1) for x in a.results])
    else:
        root = a.manifest.resolve().parent
        spec = load(a.manifest)
    if a.case:
        spec["cases"] = [c for c in spec["cases"] if c["id"] in a.case]
    adapter = a.adapter.resolve() if a.adapter else None
    normalize(spec, root, a.generate, adapter)
    if labels and a.case:
        labels = [x for x in labels if x["case"] in a.case]
        planned = set(planned_samples(spec))
        if not any((x["case"], x["variant"], x.get("repeat", 1)) in planned for x in labels):
            raise ValueError("筛选后没有对应案例、方案或轮次的预期项")
    profile = {}
    if a.judge:
        provider, model = a.judge.split("/", 1)
        if not model or not provider:
            p.error("需要 provider/model")
        profile = dict(provider=provider, model=model)
        if provider != "ollama":
            profile["reasoning_effort"] = a.effort
        elif not any(v.get("probes") for c in spec["cases"] for v in c["variants"]):
            p.error("本机定向模型需要 probes")
    out = (a.output or Path(".local/evals") / datetime.now().strftime("v2-%Y%m%d-%H%M%S")).resolve()
    out.mkdir(parents=True)
    save(out / "manifest.json", {**spec, "source_root": str(root)})
    save(out / "profile.json", profile)
    if labels:
        save(out / "expected.json", labels)
    save(out / "schema.json", FullAnswer.model_json_schema())
    shutil.copyfile(ROOT / "rubric.md", out / "rubric.md")
    shutil.copyfile(ROOT / "reader.md", out / "reader.md")
    rows = []

    def run(c):
        return evaluate(c, root, out, profile, a.rounds, a.generate, adapter)

    with ThreadPoolExecutor(a.workers) as pool:
        for group in pool.map(run, spec["cases"]):
            rows.extend(group)
            save(out / "results.json", rows)
    return export(out)


def main(argv=None):
    try:
        return execute(argv)
    except (OSError, ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
