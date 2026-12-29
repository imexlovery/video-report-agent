"""Compare V2 scores without changing their scale, weights or saved evidence."""

from collections import Counter, defaultdict
from itertools import combinations
from statistics import mean, median

from .quality import AXES


def receipt_error(review, *, legacy=False):
    default_stop = "stop" if legacy else None
    receipt = review.get("receipt") or {}
    if receipt.get("status") != "validated" or receipt.get("stop_reason", default_stop) != "stop":
        return "无有效回执"
    if (reader := receipt.get("reader")) and (
        reader.get("status") != "validated" or reader.get("stop_reason", default_stop) != "stop"
    ):
        return "初读未完成"
    if not legacy and not receipt.get("model"):
        return "缺少评委模型"
    return None


def exclusion(row, review):
    """An invalid receipt must not be rescued by a finite partial score."""
    if row.get("errors") or row.get("generation", {}).get("status", "complete") != "complete":
        return "样本错误"
    if row.get("scope") != "full":
        return "未做全文评审"
    quality = review.get("quality") or {}
    if review.get("errors") or quality.get("errors"):
        return "评审或证据校验错误"
    if reason := receipt_error(review):
        return reason
    number = review.get("round")
    if (
        type(number) is not int
        or number < 1
        or sum(a.get("round") == number for a in row["reviews"]) != 1
    ):
        return "缺失或重复评审轮号"
    if not quality:
        return "无六维评审"
    return None


def scores(row, review, *, require_v2=True):
    reason = exclusion(row, review)
    quality = review.get("quality") or {}
    if not reason and require_v2 and quality.get("version") != 2:
        reason = "评分版本不同"
    values = {}
    for key in AXES:
        axis = quality.get("axes", {}).get(key) or {}
        score = axis.get("score")
        if (
            not reason
            and not axis.get("invalid")
            and type(score) in (int, float)
            and 0 <= score <= 6
        ):
            values[key] = score
    return values, reason


def judge_key(review):
    meta = review.get("receipt") or {}
    return tuple(meta.get(k) for k in ("provider", "model", "reasoning_effort"))


def mark_pairs(rows):
    """Keep legacy batches viewable without mixing versions in paired mode."""
    modern = any((a.get("quality") or {}).get("version") == 2 for r in rows for a in r["reviews"])
    for row in rows:
        for review in row["reviews"]:
            values, reason = scores(row, review, require_v2=modern)
            review.update(
                pair_axes=list(values), pair_excluded=reason, pair_judge=judge_key(review)
            )


def reliability(rows):
    """One V2 batch. Average all pairwise absolute gaps within each saved report."""
    variants = list(dict.fromkeys(row["variant"] for row in rows))
    reports = Counter((r["case"], r["repeat"], r["variant"]) for r in rows)
    detail = []
    panel = defaultdict(dict)
    gaps = {k: [] for k in AXES}
    for i, row in enumerate(rows, 1):
        case, repeat, variant = row["case"], row["repeat"], row["variant"]
        observations = []
        for j, review in enumerate(row["reviews"], 1):
            values, reason = scores(row, review)
            if reports[case, repeat, variant] > 1:
                values, reason = {}, "重复报告标识"
            number = review.get("round")
            judge = judge_key(review)
            detail.append(
                dict(
                    row=i,
                    review=j,
                    case=case,
                    variant=variant,
                    repeat=repeat,
                    round=number,
                    excluded=reason,
                    scores=values,
                    judge=judge,
                )
            )
            observations.append(detail[-1])
            if type(number) is int:
                panel[case, repeat, number][variant] = detail[-1]
        for key in AXES:
            pairs = [
                dict(rounds=[a["round"], b["round"]], gap=abs(a["scores"][key] - b["scores"][key]))
                for a, b in combinations(observations, 2)
                if key in a["scores"] and key in b["scores"] and a["judge"] == b["judge"]
            ]
            if pairs:
                gaps[key].append(dict(row=i, pairs=pairs, mean=mean(p["gap"] for p in pairs)))

    axes = {}
    for key, (label, _) in AXES.items():
        used = []
        by_case = defaultdict(lambda: defaultdict(list))
        for (case, repeat, number), records in panel.items():
            if (
                len(records) != len(variants)
                or any(key not in r["scores"] for r in records.values())
                or len({r["judge"] for r in records.values()}) != 1
            ):
                continue
            used.append(dict(case=case, repeat=repeat, round=number))
            for name, record in records.items():
                by_case[case][repeat, name].append(record["scores"][key])
        means = []
        for name in variants:
            case_scores = [
                mean(mean(vals) for (_, v), vals in grouped.items() if v == name)
                for grouped in by_case.values()
            ]
            means.append(mean(case_scores) if case_scores else None)
        noise = [g["mean"] for g in gaps[key]]
        axes[key] = dict(
            label=label,
            reports=len(noise),
            gaps=gaps[key],
            mae=mean(noise) if noise else None,
            median=median(noise) if noise else None,
            pairs=sum(len(g["pairs"]) for g in gaps[key]),
            used=used,
            cases=len(by_case),
            means=means,
            excluded=len(panel) - len(used),
            spread=max(means) - min(means) if used else None,
        )
    return dict(
        variants=variants,
        axes=axes,
        rounds=detail,
        invalid=sum(bool(r["excluded"]) for r in detail),
        reports=len(rows),
    )
