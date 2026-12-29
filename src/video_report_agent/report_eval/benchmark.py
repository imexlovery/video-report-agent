"""Offline V3 import and export. Does not invoke generation, a browser or a judge."""

import argparse
import csv
import io
import json
import re
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .blind import audit_notes, judge_groups
from .comparison import compare, label
from .observations import METRICS, collect, name, read, record
from .reliability import reliability


def history(path, guide, index):
    rows = json.loads(read(path) or "null")
    if not isinstance(rows, list) or not rows:
        raise ValueError("历史数据须为 V2 results.json 数组")
    if not all(
        isinstance(r, dict)
        and type(r.get("repeat")) is int
        and r["repeat"] > 0
        and name(r.get("case"))
        and name(r.get("variant"))
        for r in rows
    ):
        raise ValueError("历史样本缺少案例、方案或有效生成轮次")
    try:
        batch = reliability(rows)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("无法识别 V2 样本或评审轮次") from exc
    variants = {
        v: label(guide, "variants", v, f"版本 {i + 1}") for i, v in enumerate(batch["variants"])
    }
    cases = {v: f"样本 {i + 1}" for i, v in enumerate(dict.fromkeys(r["case"] for r in rows))}
    batch["title"] = name(guide.get("title")) or f"批次 {index}"
    batch["variants"] = list(variants.values())
    batch["trace"] = dict(history=index, file=str(path), variants=variants, cases=cases)
    for r in batch["rounds"]:
        r["trace"] = dict(judge=r.pop("judge"))
        r["case"], r["variant"] = cases[r["case"]], variants[r["variant"]]
        if type(r["round"]) is not int:
            r["round"] = None
    for axis in batch["axes"].values():
        for r in axis["used"]:
            r["case"] = cases[r["case"]]
    return batch


def analyze(root, guide, histories):
    if not isinstance(guide.get("focus", []), list) or not isinstance(
        guide.get("history", {}), dict
    ) or any(not isinstance(item, dict) for item in guide.get("history", {}).values()):
        raise ValueError("focus 应为列表，history 应按批次提供对象")
    rows = collect(root) if root else []
    if root and not rows:
        raise ValueError("没有找到 jobs 或 plus/runs 下的实验记录")
    analysis = compare(rows, guide)
    notes, controls = audit_notes(root, guide) if root else ([], [])
    focus = [
        s["id"]
        for route in guide.get("focus", [])
        for s in analysis["schemes"]
        if s["trace"]["route"] == route
    ]
    return dict(
        version=3,
        created=datetime.now().astimezone().isoformat(timespec="seconds"),
        title=name(guide.get("title")) or "视频报告实验对照",
        summary=name(guide.get("summary")),
        focus=focus,
        rows=rows,
        **analysis,
        notes=notes,
        controls=controls,
        judges=judge_groups(root, rows, analysis["blocked"]) if root else [],
        history=[
            history(p, guide.get("history", {}).get(str(i), {}), i)
            for i, p in enumerate(histories, 1)
        ],
    )


def public(data):
    if isinstance(data, dict):
        return {k: public(v) for k, v in data.items() if k != "trace"}
    if isinstance(data, list):
        return [public(v) for v in data]
    if isinstance(data, str) and re.search(
        r"(?:[A-Za-z]:[\\/]|file:|~?/[^/\s<>]+/|https?://|[\w.-]+@[\w.-]+\.)", data, re.I
    ):
        raise ValueError("公开说明含路径或敏感标识，请使用匿名短名")
    return data


def table(rows):
    def safe(cell):
        if isinstance(cell, str) and cell.lstrip().startswith(
            ("=", "+", "-", "@", "＝", "＋", "－", "＠")
        ):
            return "'" + cell
        return cell

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    if rows:
        writer.writerow(rows[0])
        for row in rows:
            writer.writerow(map(safe, row.values()))
    return "\ufeff" + buffer.getvalue()


def csv_files(data):
    runs, logs, samples, schemes, pairs, ratings = [], [], [], [], [], []
    for r in data["rows"]:
        t = r["trace"]
        media = r["attempts"][-1]["media"] or {}
        check = r["visual"] or {}
        runs.append(
            dict(
                id=r["id"],
                case=t["case"],
                scheme=r["scheme"],
                route=t["route"],
                model=t["model"],
                provider=t["provider"],
                effort=t["effort"],
                input_kind=r["kind"],
                state=r["state"],
                eligible=r["eligible"],
                retries=r["retries"],
                **r["metrics"],
                requests=media.get("requests"),
                cursor_pages=media.get("continuation"),
                distinct=media.get("distinct"),
                union_seconds=media.get("seconds", {}).get("any"),
                visual=check.get("status"),
                shots=check.get("shots"),
                warnings="、".join(r["warnings"]),
                folder=t["folder"],
                record=t["record"],
            )
        )
        for a in r["attempts"]:
            m = a["media"] or {}
            logs.append(
                dict(
                    id=r["id"],
                    attempt=a["attempt"],
                    source=a["source"],
                    **a["tokens"],
                    requests=m.get("requests"),
                    cursor_pages=m.get("continuation"),
                    failed=m.get("failed"),
                    ranges=json.dumps(m.get("ranges")),
                    log=a["trace"],
                    turn_lines=json.dumps(a["lines"]),
                )
            )
    for s in data["schemes"]:
        schemes.append(
            dict(
                id=s["id"],
                title=s["title"],
                **s["trace"],
                input_kind=s["kind"],
                runs=s["runs"],
                **s["states"],
                eligible=s["eligible"],
                retries=s["retries"],
                cases=s["cases"],
                common_cases="、".join(data["common"]),
                common_runs=s["common"]["runs"],
                **{f"common_{k}": s["common"]["metrics"][k]["mean"] for k in METRICS},
                **{f"common_{k}_cases": "、".join(data["common_by_metric"][k]) for k in METRICS},
                **{
                    f"{k}_{v}": s["metrics"][k][v]
                    for k in METRICS
                    for v in ("mean", "n", "sum", "runs")
                },
            )
        )
    for g in data["samples"]:
        samples.append(
            dict(
                case=g["case"],
                scheme=g["scheme"],
                runs=" ".join(g["runs"]),
                used=" ".join(g["used"]),
                **{f"{k}_{v}": n for k, d in g["stats"].items() for v, n in d.items()},
            )
        )
    for p in data["pairs"]:
        for key, stat in p["metrics"].items():
            pairs.append(
                dict(
                    left=p["left"],
                    right=p["right"],
                    metric=key,
                    n=len(stat["observations"]),
                    cases="、".join(r["case"] for r in stat["observations"]),
                    left_mean=stat["left"],
                    right_mean=stat["right"],
                    delta=stat["delta"],
                    ratio=stat["ratio"],
                )
            )
    for group in data["judges"]:
        for j in group["rounds"]:
            for item in j["items"]:
                ratings.append(
                    dict(
                        id=j["id"],
                        case=group["case"],
                        state=j["state"],
                        **item,
                        selected=(item["run"] in j["pick"] if j["state"] == "complete" else None),
                        order=group["order"],
                        result=group["result"],
                        file=j["trace"]["file"],
                    )
                )
    return {
        f"{k}.csv": table(v)
        for k, v in (
            ("runs", runs),
            ("schemes", schemes),
            ("samples", samples),
            ("attempts", logs),
            ("pairs", pairs),
            ("judges", ratings),
        )
    }


def export_snapshot(data, out, refresh):
    payload = json.dumps(public(data), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    template = Path(__file__).with_name("benchmark.html").read_text(encoding="utf-8")
    files = {
        **csv_files(data),
        "summary.json": json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False),
        "index.html": template.replace("/*SNAPSHOT*/", payload.replace("<", r"\u003c")),
    }
    if any((out / key).is_symlink() for key in files):
        raise ValueError("输出含符号链接，已停止")
    if any((out / key).exists() for key in files) and (
        not refresh or record(out / "summary.json").get("version") != 3
    ):
        raise ValueError("请选择新目录，刷新已有 V3 结果须指定 --refresh")
    out.mkdir(exist_ok=True, parents=True)
    for key, content in files.items():
        with NamedTemporaryFile("w", dir=out, delete=False, encoding="utf-8") as tmp:
            tmp.write(content)
        Path(tmp.name).replace(out / key)


def summarize(argv):
    p = argparse.ArgumentParser(prog="report-eval summarize", description="只读导入本地实验")
    p.add_argument("root", nargs="?", type=Path, help="含 jobs 或 plus/runs 的目录")
    p.add_argument(
        "--history", action="append", default=[], type=Path, help="V2 results.json，可重复"
    )
    p.add_argument("--guide", type=Path, help="人工确认的公开别名、抽查与重复关系 JSON")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--refresh", action="store_true", help="替换指定 V3 目录的汇总文件")
    args = p.parse_args(argv)
    if not args.root and not args.history:
        p.error("请给出实验目录或 --history")
    root = args.root.resolve() if args.root else None
    histories = [h.resolve() for h in args.history]
    out = args.output.resolve()
    sources = ([root] if root else []) + histories
    if args.guide:
        sources.append(args.guide.resolve())
    if any(out.is_relative_to(s) or s.is_relative_to(out) for s in sources):
        raise ValueError("输出目录与输入目录不能重叠")
    guide = record(args.guide.resolve()) if args.guide else {}
    if args.guide and not guide:
        raise ValueError("公开说明文件不可读或为空")
    data = analyze(root, guide, histories)
    export_snapshot(data, out, args.refresh)
    print(
        out / "index.html",
        f"{len(data['rows'])} 次运行，{len(data['schemes'])} 个方案，"
        f"{sum(r['eligible'] for r in data['rows'])} 次可比较",
    )
    return 0
