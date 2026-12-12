"""Evidence-backed, criterion-referenced ratings for full reviews only."""

from collections import Counter
from statistics import mean
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictInt

AXES = {
    "fidelity": ("事实忠实", ["fidelity", "logic", "attribution"]),
    "coverage": ("核心覆盖", ["coverage", "conditions", "basis"]),
    "depth": ("解释深度", ["depth", "mechanism", "application"]),
    "readability": ("内容可读性", ["readability"]),
    "style": ("文风自然", ["concrete", "wording", "voice", "rhythm"]),
    "visual": ("视觉呈现", ["visual", "desktop", "mobile"]),
}
LABELS = {
    "fidelity": "事实与数量",
    "logic": "关系与顺序",
    "attribution": "归属与判断强度",
    "coverage": "核心答案",
    "conditions": "条件与例外",
    "basis": "关键依据",
    "depth": "为什么成立",
    "mechanism": "推导与过程",
    "application": "实例与迁移",
    "readability": "上下文衔接",
    "concrete": "具体与直接",
    "wording": "搭配与句法",
    "voice": "视角与归属",
    "rhythm": "节奏与精练",
    "visual": "层级与定位",
    "desktop": "桌面阅读",
    "mobile": "手机阅读",
}
WEIGHTS = {"minor": 1, "major": 3, "critical": 6}
GROUP = {"narration": "style", "video": "coverage"}


class Rating(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    score: StrictInt
    blocks: list[str]
    reason: str


class Passage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    block: str
    action: Literal["keep", "polish", "rewrite", "unclear"]
    reason: str


EDIT_SCALE = {"keep": 6, "polish": 3, "rewrite": 1, "unclear": 0}


def sample_blocks(blocks, limit=16):
    # Sample by document position, never by a suspect word or a variant label.
    ids = [
        key
        for key, b in blocks.items()
        if key.startswith("b")
        and b.get("tag") in {"p", "li", "dd", "blockquote", "td"}
        and b["text"].strip()
    ]
    if len(ids) <= limit:
        return ids
    return [ids[round(i * (len(ids) - 1) / (limit - 1))] for i in range(limit)]


def assess(ratings, req, checks, passages, evidence_errors=()):
    """Use the defect budget as a ceiling, not a second deduction from the rating."""
    errors = []
    by_key = {}
    rejected = set()
    for item in ratings:
        key = item.key
        if key not in LABELS or key in by_key:
            rejected.add(key)
            errors.append(f"未知或重复质量分项 {key}")
            continue
        before = len(errors)
        if not -1 <= item.score <= 6 or not item.reason.strip():
            errors.append(f"分数或理由无效 {key}")
        if any(
            b not in req["blocks"] or (key not in AXES["visual"][1] and not b.startswith("b"))
            for b in item.blocks
        ):
            errors.append(f"评分引用不存在 {key}")
        if item.score >= 0 and not item.blocks:
            errors.append(f"评分缺少正文定位 {key}")
        if item.score >= 5 and len(set(item.blocks)) < 2:
            errors.append(f"高分至少需要两处不同依据 {key}")
        if len(errors) != before:
            rejected.add(key)
        by_key[key] = item.model_dump()
    for key in LABELS.keys() - by_key.keys():
        rejected.add(key)
        errors.append(f"质量评分缺项 {key}")

    sample = req["style_sample"]
    valid_sample = sorted(p.block for p in passages) == sorted(sample) and all(
        p.reason.strip() for p in passages
    )
    if not valid_sample:
        errors.append("文风抽样有遗漏、重复、越界或理由为空")
    axes = {}
    for key, (label, parts) in AXES.items():
        records = []
        for index, finding in enumerate(checks):
            prefix = finding["check"].split(".")[0]
            if GROUP.get(prefix, prefix) == key:
                records.append((index, finding))

        # Only merge the same cited passage within this axis. Unlocated omissions
        # remain distinct by checkpoint. Do not count repeated flags as more checks.
        issues = {}
        for index, f in records:
            if f["status"] != "fail":
                continue
            anchor = (
                (f["block"], "".join(f["quote"].split()))
                if f["quote"]
                else (
                    f["check"],
                    f["shot"],
                    f["reason"],
                    tuple((s["id"], s["quote"]) for s in f["source"]),
                )
            )
            if anchor not in issues or WEIGHTS[f["severity"]] > WEIGHTS[issues[anchor]]:
                issues[anchor] = f["severity"]

        items = [dict(**by_key[p], label=LABELS[p]) for p in parts if p not in rejected]
        # Checkpoint evidence is supplemental. A video reference is not evidence
        # of what the author saw when there is no actual transcript.
        supported = any(
            f["status"] != "review" and not f["check"].startswith("video.") for _, f in records
        )
        invalid = len(items) != len(parts) or any(
            message.startswith(f["check"] + " ") for _, f in records for message in evidence_errors
        )
        raw = None
        if supported and not invalid and all(p["score"] >= 0 for p in items):
            raw = mean(p["score"] for p in items)
        # Extra findings add cost, not opportunities. Unlike a binary failure,
        # a critical finding invalidates the axis even in a large checkpoint set.
        counts = Counter(issues.values())
        loss = sum(WEIGHTS[s] for s in issues.values())
        judged = len({f["check"] for _, f in records if f["status"] != "review"})
        ceiling = None
        if judged:
            ceiling = 0 if counts["critical"] else max(1, 6 - loss / judged)
        edit_score = None
        extra = {}
        if key == "style":
            if valid_sample and sample:
                edit_score = mean(EDIT_SCALE[p.action] for p in passages)
                extra["passages"] = [p.model_dump() for p in passages]
                extra["edit_score"] = edit_score
            else:
                invalid = True
        available = raw is not None and ceiling is not None and not invalid
        axes[key] = dict(
            **extra,
            invalid=invalid,
            label=label,
            items=items,
            checks=[i for i, _ in records],
            pending=sum(f["status"] == "review" for _, f in records),
            counts={s: counts[s] for s in WEIGHTS},
            judged=judged,
            raw=raw,
            ceiling=ceiling,
            score=min(raw, ceiling, 6 if edit_score is None else edit_score) if available else None,
        )
    return {"version": 2, "axes": axes, "errors": errors.copy()}, errors


class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid")
    block: str
    burden: Literal["direct", "reread", "infer", "blocked"]
    retelling: str
    reason: str


class ReaderAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    readings: list[Reading]


READ_SCALE = {"direct": 6, "reread": 4, "infer": 2, "blocked": 0}


def apply_readings(quality, sample, readings):
    """Reading effort is assessed without the transcript or the full judge's answer."""
    axis = quality["axes"]["readability"]
    axis["score"] = None
    if not sample:
        return
    if sorted(r.block for r in readings) != sorted(sample) or any(
        not r.retelling.strip() or not r.reason.strip() for r in readings
    ):
        raise ValueError("初读抽查有遗漏、重复、越界或缺少复述依据")
    effort = mean(READ_SCALE[r.burden] for r in readings)
    axis.update(readings=[r.model_dump() for r in readings], reader_score=effort)
    if axis["raw"] is not None and not axis["invalid"]:
        # The full judge's flow findings apply only to the flow component.
        # A critical error still overrides the whole axis.
        flow = axis["items"][0]["score"]
        axis["raw"] = (flow + 2 * effort) / 3
        axis["flow_ceiling"] = axis["ceiling"]
        axis["score"] = (
            0 if axis["counts"]["critical"] else (min(flow, axis["flow_ceiling"]) + 2 * effort) / 3
        )
