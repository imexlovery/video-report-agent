"""Post-hoc comparisons. Keep missing evidence, disagreements and blind spots visible."""

from collections import Counter

from .judge import check_quote, compact


def targets(key, pattern):
    return any(key == p or key.startswith(p + ".") for p in pattern.split("|"))


def outcome(row, review, test):
    rows = [
        f
        for f in row["rules"] + review["checks"]
        if targets(f["check"], test["check"])
        and (row["scope"] != "browser" or f["origin"] == "browser")
    ]
    if not rows:
        return "missing"
    anchor = test.get("anchor")
    block = test.get("block")
    if anchor or block:
        blocks = {
            k
            for k, b in row["blocks"].items()
            if (not block or k == block) and (not anchor or check_quote(anchor, b["text"]))
        }
        if anchor and test["check"].startswith(("relation", "diagram")):
            blocks = {k for k in blocks if k.startswith("g")}
        if len(blocks) != 1:
            return "ambiguous"
        at = [
            f
            for f in rows
            if f["block"] in blocks and (not anchor or check_quote(anchor, f["quote"]))
        ]
        if not at:
            if row["scope"] != "full" or "reading" in test or "input_status" in test:
                return "missing"
            if any(f["status"] == "review" for f in rows):
                return "review"
            return "clear"
        rows = at
    status = next(s for s in ("fail", "review", "pass") if any(f["status"] == s for f in rows))
    if status != "review" and not any(
        all(f.get(key) == test[key] for key in ("reading", "input_status") if key in test)
        for f in rows
        if f["status"] == status
    ):
        return "misread"
    return status


def complete_review(row, review, *, stability_only=False):
    """Reject partial or ambiguously numbered saved reviews on re-export."""
    rounds = [item.get("round") for item in row["reviews"]]
    if row.get("expected_rounds", len(rounds)) != len(rounds):
        return False
    if any(type(n) is not int for n in rounds) or sorted(rounds) != list(range(1, len(rounds) + 1)):
        return False
    if row.get("scope") != "full":
        return stability_only or "scope" in row
    receipt = review.get("receipt") or {}
    if receipt.get("status") != "validated" or receipt.get("stop_reason", "stop") != "stop":
        return False
    reader = receipt.get("reader")
    if reader and (
        reader.get("status") != "validated" or reader.get("stop_reason", "stop") != "stop"
    ):
        return False
    if stability_only and "titles" not in row:
        # Historical comparisons without an inventory can compare observed checks only.
        return True
    keys = {item["check"] for item in review["checks"]}
    return bool(keys) and keys == set(row.get("titles", {}))


def calibrate(rows, expected):
    results = []
    for e in expected:
        if e["want"] not in ("pass", "fail", "review"):
            raise ValueError("无效的预期状态")
        matches = [
            r
            for r in rows
            if r["case"] == e["case"]
            and r["variant"] == e["variant"]
            and r["repeat"] == e.get("repeat", 1)
        ]
        r = matches[0] if len(matches) == 1 else None
        reviews = (r and r["reviews"]) or [None]
        for review in reviews:
            if len(matches) > 1:
                status = "ambiguous"
            elif (
                not review or r.get("errors") or _finding_errors(review)
                or not complete_review(r, review)
            ):
                status = "missing"
            else:
                status = outcome(r, review, e)
            if status == "misread":
                category = "misread"
            elif status in ("missing", "ambiguous"):
                category = "invalid"
            elif status == e["want"] or (status == "clear" and e["want"] == "pass"):
                category = "match"
            elif status == "review":
                category = "unresolved"
            elif status == "fail":
                category = "false_positive" if e["want"] == "pass" else "overclaim"
            elif e["want"] == "fail":
                category = "miss"
            else:
                category = "overclaim"
            number = review.get("round") if review else None
            results.append(dict(**e, round=number, actual=status, category=category))
    return dict(counts=dict(Counter(r["category"] for r in results)), items=results)


def _finding_errors(review):
    # A missing quality rating does not make two identical findings disagree.
    score_errors = (review.get("quality") or {}).get("errors", [])
    return [e for e in review["errors"] if e not in score_errors]


def stability(rows):
    comparisons = []
    excluded = 0
    for r in rows:

        def signatures(review):
            keys = {}
            for f in review["checks"]:
                if f["origin"] == "literal":
                    continue
                key = f["check"]
                if f["origin"] == "focus":
                    key += "@" + f["block"]
                place = f["block"] or f["shot"]
                keys.setdefault(key, set()).add(
                    (
                        f["status"],
                        f["severity"],
                        f.get("reading", ""),
                        f.get("input_status", ""),
                        compact(f["quote"]) if f["status"] != "pass" else "",
                        place if f["status"] != "pass" else "",
                    )
                )
            return {k: sorted(v) for k, v in keys.items()}

        if len(r["reviews"]) < 2:
            continue
        first = signatures(r["reviews"][0])
        for review in r["reviews"][1:]:
            if r.get("errors") or any(
                _finding_errors(a) or not complete_review(r, a, stability_only=True)
                for a in (r["reviews"][0], review)
            ):
                excluded += 1
                continue
            other = signatures(review)
            for k in sorted(first.keys() | other.keys()):
                a, b = first.get(k), other.get(k)
                match = bool(a and b and a == b)
                comparisons.append(
                    dict(
                        case=r["case"],
                        variant=r["variant"],
                        repeat=r["repeat"],
                        check=k,
                        round=review["round"],
                        first=a,
                        other=b,
                        match=match,
                    )
                )
    return dict(
        excluded=excluded,
        total=len(comparisons),
        same=sum(x["match"] for x in comparisons),
        differences=[x for x in comparisons if not x["match"]],
    )
