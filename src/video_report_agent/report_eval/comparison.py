"""Descriptive statistics over cases. A retry, a repeated generation and a judge round differ."""

from collections import Counter, defaultdict
from itertools import combinations
from statistics import mean, stdev

from .observations import METRICS, STATES, name, obj


def label(guide, field, value, fallback):
    # Only operator-provided public aliases, never names found inside a run.
    return name(obj(guide.get(field)).get(value)) or fallback


def identify(rows, guide):
    cases, schemes, models = {}, {}, {}
    repeats = obj(guide.get("repeat_of"))
    for row in rows:
        t = row["trace"]
        case = t["case"]
        if not case or not t["route"]:
            row.update(case="未归属", scheme="")
            continue
        cases.setdefault(case, label(guide, "cases", case, f"样本 {len(cases) + 1}"))
        row["case"] = cases[case]
        route = name(repeats.get(t["route"])) or t["route"]
        provider, model, effort = t["provider"], t["model"], t["effort"]
        models.setdefault(
            (provider, model), label(guide, "models", model, f"模型 {len(models) + 1}")
        )
        key = route, provider, model, effort, row["kind"]
        if key not in schemes:
            i = len(schemes) + 1
            schemes[key] = dict(
                id=f"S{i:02d}",
                title=label(guide, "routes", route, f"方案 {i}"),
                model=models[provider, model] if model else "模型未知",
                effort=effort
                if effort in ("low", "medium", "high", "max", "xhigh")
                else label(guide, "efforts", effort, "未知"),
                kind=row["kind"],
                trace=dict(route=route, model=model, provider=provider, effort=effort),
            )
        row["scheme"] = schemes[key]["id"]
    if len(set(cases.values())) != len(cases):
        raise ValueError("样本的公开名称不能重复")
    return list(schemes.values()), cases


def describe(values):
    xs = [x for x in values if x is not None]
    return dict(
        n=len(xs),
        mean=mean(xs) if xs else None,
        min=min(xs, default=None),
        max=max(xs, default=None),
        sd=stdev(xs) if len(xs) > 1 else None,
    )


def case_summary(case, scheme, group):
    valid = [r for r in group if r["eligible"]]
    # Conflicting run identities should never silently become extra repetitions.
    numbers = [r["trace"]["repeat"] for r in valid if r["trace"]["repeat"] is not None]
    conflict = len(set(numbers)) != len(numbers) or any(
        len({r["trace"]["inputs"].get(k) for r in valid}) > 1
        for k in ("transcript", "video", "skill", "writing")
    )
    if conflict:
        for row in valid:
            row["warnings"].append("重复编号或输入不一致，排除比较")
            row["eligible"] = False
        valid = []
    return dict(
        case=case,
        scheme=scheme,
        runs=[r["id"] for r in group],
        used=[r["id"] for r in valid],
        stats={k: describe([r["metrics"][k] for r in valid]) for k in METRICS},
    )


def compare(rows, guide):
    schemes, cases = identify(rows, guide)
    groups = defaultdict(list)
    for r in rows:
        if r["scheme"]:
            groups[r["scheme"], r["case"]].append(r)
    summaries = {key: case_summary(key[1], key[0], group) for key, group in groups.items()}
    # Check explicit video identity within a case even between different input modes.
    blocked = set()
    for case in cases.values():
        sample = [r for r in rows if r["case"] == case and r["eligible"]]
        for ids in (
            [r["trace"]["video_id"] for r in sample],
            [r["trace"]["inputs"].get("video") for r in sample],
        ):
            if len(set(filter(None, ids))) > 1:
                blocked.add(case)
    common = [
        c
        for c in cases.values()
        if c not in blocked and all(summaries.get((s["id"], c), {}).get("used") for s in schemes)
    ]
    common_by_metric = {
        k: [c for c in common if all(summaries[s["id"], c]["stats"][k]["n"] for s in schemes)]
        for k in METRICS
    }
    for s in schemes:
        subset = [r for r in rows if r["scheme"] == s["id"]]
        samples = [v for (i, c), v in summaries.items() if i == s["id"] and v["used"]]
        states = Counter(r["state"] for r in subset)
        metrics = {k: describe([v["stats"][k]["mean"] for v in samples]) for k in METRICS}
        cohort = [v for v in samples if v["case"] in common]
        shared = {
            k: describe([summaries[s["id"], c]["stats"][k]["mean"] for c in common_by_metric[k]])
            for k in METRICS
        }
        # Sums describe observed spend, never impute an unknown usage.
        for k, m in metrics.items():
            xs = [r["metrics"][k] for r in subset if r["eligible"] and r["metrics"][k] is not None]
            m.update(sum=sum(xs) if xs else None, runs=len(xs))
        s.update(
            states={k: states[k] for k in STATES},
            runs=len(subset),
            cases=len(samples),
            eligible=sum(r["eligible"] for r in subset),
            retries=sum(r["retries"] for r in subset),
            common=dict(
                cases=len(cohort), runs=sum(len(g["used"]) for g in cohort), metrics=shared
            ),
            metrics=metrics,
        )
    pairs = []
    for a, b in combinations(schemes, 2):
        left, right = a["id"], b["id"]
        matched = {}
        for k in METRICS:
            observations = []
            for c in cases.values():
                if c in blocked or (left, c) not in summaries or (right, c) not in summaries:
                    continue
                x, y = (summaries[v, c]["stats"][k]["mean"] for v in (left, right))
                if x is not None and y is not None:
                    observations.append(dict(case=c, left=x, right=y, delta=y - x))
            x, y = (
                mean(o[v] for o in observations) if observations else None
                for v in ("left", "right")
            )
            matched[k] = dict(
                observations=observations,
                left=x,
                right=y,
                delta=y - x if observations else None,
                ratio=y / x if x else None,
            )
        pairs.append(dict(left=left, right=right, metrics=matched))
    return dict(
        schemes=schemes,
        cases=list(cases.values()),
        common=common,
        common_by_metric=common_by_metric,
        samples=list(summaries.values()),
        blocked=sorted(blocked),
        pairs=pairs,
    )
