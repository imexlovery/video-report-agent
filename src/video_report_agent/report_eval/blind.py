"""Resolve anonymous labels before comparing ballots. No voting across candidate sets."""

import re
from collections import defaultdict

from .observations import folders, name, obj, parse_report, read, record

READING = ("顺畅", "需润色", "难读")
FACTS = ("未见硬伤", "需核实", "明显偏差")


def agreement(rounds):
    valid = [r for r in rounds if r["state"] == "complete"]
    orders = {tuple(r["order"]) for r in valid}
    swapped = any(order[::-1] in orders for order in orders)
    if len(valid) < 2:
        order = "仅单轮" if valid else "无有效轮次"
    elif swapped:
        order = "左右已交换" if len(valid[0]["order"]) == 2 else "全序反转"
    else:
        order = "部分换序" if len(orders) > 1 else "未换位"
    outcomes = {tuple(sorted(r["pick"])) for r in valid}
    judgments = defaultdict(set)
    for r in valid:
        for item in r.get("items", []):
            for key in ("reading", "facts"):
                judgments[item["run"], key].add(item[key])
    return dict(
        order=order,
        valid=len(valid),
        invalid=len(rounds) - len(valid),
        ties=sum(len(r["pick"]) > 1 for r in valid),
        none=sum(not r["pick"] for r in valid),
        result="分歧" if len(outcomes) > 1 else "一致" if len(valid) > 1 else "未复判",
        differences=[
            dict(run=run, field=key, values=sorted(values))
            for (run, key), values in judgments.items()
            if len(values) > 1
        ],
        rounds=rounds,
    )


def ballot(folder, data, mapping, runs, root):
    answer = obj(data.get("answer"))
    reports = obj(answer.get("reports"))
    pick = answer.get("pick")
    labels = sorted(mapping)
    ok = (
        len(labels) >= 2
        and all(re.fullmatch("[A-Z]", k) for k in labels)
        and len(set(map(name, mapping.values()))) == len(labels)
        and isinstance(pick, list)
        and all(name(k) in labels for k in pick)
        and len(set(pick)) == len(pick)
        and set(reports) == set(labels)
    )
    saved = record(folder / "map.json")
    if (folder / "map.json").exists() and saved != mapping:
        ok = False
    if data.get("errors") or data.get("status") != "complete":
        ok = False
    order, votes, items = [], [], []
    source = read(folder / "blind/source.txt") or ""
    for tag in labels:
        if not re.fullmatch("[A-Z]", tag):
            continue
        options = runs.get((name(data.get("case")), name(mapping[tag])), [])
        row = options[0] if len(options) == 1 else None
        code = row["id"] if row else "?"
        order.append(code)
        if isinstance(pick, list) and tag in pick:
            votes.append(code)
        report = obj(reports.get(tag))
        quote, unit = name(report.get("quote")), name(report.get("source"))
        text = read(folder / "blind" / f"{tag}.txt") or ""
        article = parse_report(root / row["trace"]["folder"] / "report.html") if row else None
        located = bool(
            quote.strip()
            and quote in text
            and article
            and "".join(text.split()) == "".join(article.parts)
            and re.fullmatch(r"unit-\d+", unit)
            and re.search(r"\[" + re.escape(unit) + r"\s*\|", source)
            and report.get("located", True) is True
        )
        reading = report.get("read") if report.get("read") in READING else None
        facts = report.get("facts") if report.get("facts") in FACTS else None
        if not (located and reading and facts and row and row["eligible"]):
            ok = False
        items.append(
            dict(
                tag=tag,
                run=code,
                reading=reading,
                facts=facts,
                located=located,
                unit=unit if located else None,
            )
        )
    state = "complete" if ok else ("running" if data.get("status") == "running" else "invalid")
    return dict(order=order, pick=votes if ok else [], state=state, items=items)


def judge_groups(root, rows, blocked):
    runs, groups = defaultdict(list), defaultdict(list)
    cases = {r["trace"]["case"]: r["case"] for r in rows}
    for r in rows:
        runs[r["trace"]["case"], r["trace"]["route"]].append(r)
    for i, folder in enumerate(folders(root / "plus/judge"), 1):
        path = folder / "result.json"
        if not path.exists():
            path = folder / "running.json"
        data = record(path)
        mapping = obj(data.get("mapping")) or record(folder / "map.json")
        item = ballot(folder, data, mapping, runs, root)
        if cases.get(name(data.get("case"))) in blocked:
            item.update(state="invalid", pick=[], excluded="视频标识冲突")
        item.update(
            id=f"J{i:03d}",
            trace=dict(
                file=str(path.relative_to(root)),
                mapping={k: name(v) for k, v in mapping.items()},
                provider=name(data.get("provider")),
                model=name(data.get("model")),
                effort=name(data.get("effort")),
            ),
        )
        key = (
            name(data.get("case")),
            tuple(sorted(map(name, mapping.values()))),
            name(data.get("provider")),
            name(data.get("model")),
            name(data.get("effort")),
        )
        groups[key].append(item)
    return [dict(case=cases.get(k[0], "未关联"), **agreement(v)) for k, v in groups.items()]


def audit_notes(root, guide):
    """Share only explicitly edited descriptions, never private free-form notes."""
    notes, controls = [], []
    for folder in folders(root / "audit"):
        path = folder / "notes.txt"
        lines = (read(path) or "").splitlines()
        if not lines:
            continue
        entry = obj(obj(guide.get("audit")).get(folder.name))
        code = f"A{len(notes) + 1:02d}"
        notes.append(
            dict(
                id=code,
                trace=str(path.relative_to(root)),
                lines=len(lines),
                title=name(entry.get("title")),
                text=name(entry.get("text")),
            )
        )
        for test in entry.get("controls", []):
            rounds = []
            for line, left, right, pick in test["rounds"]:
                if (
                    not 1 <= line <= len(lines)
                    or left == right
                    or pick not in ("L", "R", "tie")
                    or sorted([left, right]) != sorted(test["candidates"])
                ):
                    raise ValueError("盲判转录位置或左右映射无效")
                selected = [left, right] if pick == "tie" else [left if pick == "L" else right]
                rounds.append(dict(order=[left, right], pick=selected, line=line, state="complete"))
            controls.append(
                dict(
                    source=code,
                    title=test["title"],
                    axis=test["axis"],
                    expected=test["expected"],
                    **agreement(rounds),
                )
            )
    return notes, controls
