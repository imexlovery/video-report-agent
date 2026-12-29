"""Synthetic quality checks. No provider calls or personal samples."""

import json
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from video_report_agent.report_eval import judge
from video_report_agent.report_eval.__main__ import export
from video_report_agent.report_eval.calibration import stability
from video_report_agent.report_eval.quality import LABELS, Passage, Rating, assess, sample_blocks

BLOCKS = {"b1": {"text": "先核对姓名。"}, "b2": {"text": "再核对号码。"}}
REQ = {"blocks": BLOCKS, "style_sample": list(BLOCKS)}


def ratings(n=4):
    return [Rating(key=k, score=n, blocks=list(BLOCKS), reason="两步交代清楚") for k in LABELS]


def passages(*actions):
    return [
        Passage(block=f"b{i}", action=a, reason="说明了核对对象") for i, a in enumerate(actions, 1)
    ]


def check(key="style.ai", level="none", block="b1"):
    return dict(
        check=key,
        severity=level,
        status="pass" if level == "none" else "fail",
        block=block,
        quote=BLOCKS[block]["text"],
        reason="有多余转述",
        shot="",
        source=[],
        input_status="unknown",
    )


def style(records, scores=4, actions=("keep", "keep")):
    result, errors = assess(ratings(scores), REQ, records, passages(*actions))
    assert not errors
    return result["axes"]["style"]


def test_missing_issues_do_not_earn_full_marks_and_style_has_four_parts():
    assert style([check()])["score"] == 4
    a = ratings()
    next(x for x in a if x.key == "wording").score = 1
    result, errors = assess(a, REQ, [check()], passages("keep", "keep"))
    assert not errors
    assert result["axes"]["style"]["score"] == 3.25
    assert result["axes"]["depth"]["score"] is None
    assert style([check()], 5, ("polish", "rewrite"))["score"] == 2
    assert style([check()], 5, ("unclear", "unclear"))["score"] == 0


def test_issue_ceiling_counts_occurrences_normalizes_and_deduplicates():
    one = check(level="minor")
    another = check(level="minor", block="b2")
    assert style([one, one], 6)["score"] == 5
    assert style([one, another], 6)["score"] == 4
    two = style([one, another, check("narration.voice")], 6)
    assert two["score"] == 5 and two["judged"] == 2
    assert style([one, check(level="major")], 6)["score"] == 3
    assert style([check(level="critical"), check("narration.voice")])["score"] == 0
    assert style([one], 3)["score"] == 3


def test_missing_data_and_errors_are_local_to_the_axis():
    pending = {**check(), "status": "review"}
    assert style([pending])["score"] is None
    assert style([pending, check("narration.voice", "minor")], 6)["score"] == 5
    result, errors = assess(
        ratings(),
        REQ,
        [check(), check("coverage.main"), check("video.c1")],
        passages("keep", "keep"),
        ["coverage.main 来源引文错误"],
    )
    assert not errors and result["axes"]["coverage"]["score"] is None
    assert result["axes"]["style"]["score"] == 4
    assert style([], 4)["score"] is None
    for sample in [[], passages("keep"), passages("keep") * 2, passages("keep", "keep", "keep")]:
        quality, errors = assess(ratings(), REQ, [check()], sample)
        assert errors and quality["axes"]["style"]["score"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"blocks": []},
        {"blocks": ["b1", "b1"]},
        {"blocks": ["b1", "b3"]},
        {"score": 7},
        {"reason": " "},
        {"key": "extra"},
        {"key": "coverage"},
    ],
)
def test_ratings_have_known_keys_and_evidence(change):
    items = ratings(5)
    evidence = [check(), check("fidelity.logic")]
    baseline, errors = assess(items, REQ, evidence, passages("keep", "keep"))
    assert not errors and baseline["axes"]["fidelity"]["score"] == 5
    items[0] = items[0].model_copy(update=change)
    result, errors = assess(items, REQ, evidence, passages("keep", "keep"))
    assert result["axes"]["fidelity"]["invalid"]
    assert errors and result["axes"]["fidelity"]["score"] is None
    assert result["axes"]["style"]["score"] == 5


def test_blind_sample_includes_endpoints_and_excludes_headings():
    blocks = {f"b{i}": dict(text=str(i), tag="p") for i in range(1, 36)}
    blocks["b36"] = dict(text="来源", tag="h2")
    blocks["g1"] = dict(text="图", tag="figure")
    sample = sample_blocks(blocks)
    assert sample[0] == "b1" and sample[-1] == "b35" and len(set(sample)) == 16


def test_full_judge_and_radar_offline(tmp_path, monkeypatch):
    def fake(command, **kwargs):
        payload = json.loads(kwargs["input"])
        judge.save(tmp_path / "receipt.json", dict(model="fake", stop_reason="stop"))
        assert set(payload["schema"]["required"]) == {"findings", "ratings", "passages"}
        judge.save(
            tmp_path / "answer.json",
            dict(
                findings=[check()],
                ratings=[i.model_dump() for i in ratings()],
                passages=[i.model_dump() for i in passages("keep", "polish")],
            ),
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(judge.shutil, "which", lambda _: str(tmp_path / "fake/bin/pi"))
    monkeypatch.setattr(judge.subprocess, "run", fake)
    req = dict(**REQ, checks={"style.ai": "文风"}, shots=[], actual={}, reference={})
    checks, errors, receipt, quality = judge.grade(req, tmp_path, tmp_path, {"model": "fake"}, {})
    monkeypatch.undo()
    assert not errors and receipt["status"] == "validated"
    assert quality["axes"]["style"]["score"] == 4
    review = dict(checks=checks, errors=[], receipt=receipt, quality=quality, round=1)
    second = dict(review, round=2)
    row = dict(
        case="one",
        variant="A",
        scope="full",
        repeat=1,
        errors=[],
        rules=[],
        blocks=BLOCKS,
        title="标题",
        has_input=True,
        reviews=[review, second],
    )
    judge.save(
        tmp_path / "results.json",
        [row, dict(row, variant="B", reviews=[dict(review, quality=None), second])],
    )
    judge.save(tmp_path / "profile.json", {"model": "fake"})
    export(tmp_path)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 850})
        page.goto((tmp_path / "index.html").as_uri())
        assert page.locator(".radar table tr.selected b").all_inner_texts() == ["4.00", "—"]
        assert page.locator(".radar svg polygon").count() == 6
        page.evaluate("rows[0].reviews[0].quality.version=1; draw()")
        assert page.locator(".radar table tr.selected b").all_inner_texts()[0] == "—"
        page.evaluate("rows[0].reviews[0].quality.version=2; draw()")
        assert page.locator(".scale-control strong").inner_text() == "2.5–5.5 分"
        page.get_by_text("完整刻度", exact=True).click()
        assert page.locator(".scale-control strong").inner_text() == "0–6 分"
        page.get_by_text("自动放大", exact=True).click()
        for vals in [[0, 6], [3.7, 4.2], [5.99, 6], [0, 0], [None, 4], [None, None]]:
            lo, hi = page.evaluate("xs=>bounds([{values:xs.map(score=>({score}))}])", vals)
            assert 0 <= lo < hi <= 6 and all(v is None or lo <= v <= hi for v in vals)
        page.get_by_label("仅比共同有效轮次").check()
        assert page.locator(".radar table tr.selected b").all_inner_texts() == ["4.00", "4.00"]
        shown = page.locator(".rating-list section:first-child > details[open]")
        assert "第 2 轮" in shown.locator("summary").first.inner_text()
        assert "所选轮次共 2 段" in page.locator(".rating-list section:first-child").inner_text()
        shown.locator(".edits summary").click()
        assert "先核对姓名" in shown.locator(".edits").inner_text()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.evaluate("rows[1].reviews[1].pair_judge[1]='different-judge'; draw()")
        assert page.locator(".radar table tr.selected b").all_inner_texts() == ["—", "—"]
        page.get_by_text("校准", exact=True).click()
        assert "同稿复评误差" in page.locator("#content").inner_text()
        browser.close()


def test_weighted_validation_retains_strongest_duplicate_and_distinct_omissions():
    req = dict(**REQ, checks={"style.ai": "文风"}, shots=[], actual={}, reference={})
    pair = [check(level="minor"), check(level="critical")]
    for order in [pair, pair[::-1]]:
        rows, errors = judge.validate_answer({"findings": order}, req, {})
        assert not errors and len(rows) == 1 and style(rows)["score"] == 0
    req.update(checks={"coverage.main": "覆盖"}, actual={"u": "甲乙"})
    omitted = [
        dict(
            check("coverage.main", "minor"),
            quote="",
            block="",
            reason="缺少" + x,
            source=[{"id": "u", "quote": x}],
        )
        for x in "甲乙"
    ]
    rows, errors = judge.validate_answer({"findings": omitted}, req, {})
    quality, invalid = assess(ratings(), req, rows, passages("keep", "keep"))
    assert not errors and not invalid
    assert len(rows) == 2 and quality["axes"]["coverage"]["counts"]["minor"] == 2


def test_graphics_cannot_justify_top_style_rating():
    req = dict(REQ, blocks={**BLOCKS, "g1": {"text": "[图]"}, "g2": {"text": "[图]"}})
    items = ratings(6)
    next(r for r in items if r.key == "voice").blocks = ["g1", "g2"]
    result, errors = assess(
        items, req, [check(), check("readability.flow")], passages("keep", "keep")
    )
    assert errors and result["axes"]["style"]["score"] is None
    assert result["axes"]["readability"]["score"] == 6


def test_bad_passage_does_not_affect_finding_stability():
    checks = [dict(check(), origin="judge")]
    quality, errors = assess(ratings(), REQ, checks, [])
    assert errors
    row = dict(
        case="a",
        repeat=1,
        variant="x",
        reviews=[
            dict(round=1, checks=checks, errors=[]),
            dict(round=2, checks=checks, errors=errors, quality=quality),
        ],
    )
    assert stability([row])["same"] == 1
    errors.append("style.ai 引文错误")
    assert stability([row])["same"] == 0


def test_distinct_axes_and_evidence_scales():
    values = ratings()
    next(x for x in values if x.key == "attribution").score = 2
    records = [
        check(key) for key in ("fidelity.logic", "depth.why", "visual.reading", "coverage.main")
    ]
    quality, errors = assess(values, REQ, records, passages("keep", "keep"))
    assert not errors
    axes = quality["axes"]
    assert axes["fidelity"]["score"] == pytest.approx(10 / 3)
    assert axes["coverage"]["score"] == axes["depth"]["score"] == axes["visual"]["score"] == 4
    assert style([check(level="major"), check(level="major", block="b2")], 5)["score"] == 1


def test_omission_allows_real_paragraph_hint_but_not_missing_source():
    req = dict(
        **REQ, checks={"coverage.main": "遗漏"}, actual={"u": "例外"}, reference={}, shots=[]
    )
    omission = dict(
        check("coverage.main", "major"), quote="", block="b2", source=[dict(id="u", quote="例外")]
    )

    def validate(**kw):
        return judge.validate_answer({"findings": [dict(omission, **kw)]}, req, {})[1]

    assert not validate()
    assert validate(block="b99")
    assert validate(source=[])
    assert validate(quote="猜测")
    assert validate(status="pass", severity="none")


@pytest.mark.parametrize("broken", [False, True])
def test_independent_reader_never_gets_reference_or_advice(tmp_path, monkeypatch, broken):
    calls = []

    def fake(sdk, folder, profile, prompt, schema, images):
        calls.append(prompt)
        if len(calls) == 1:
            answer = dict(
                findings=[check("readability.flow")],
                ratings=[x.model_dump() for x in ratings()],
                passages=[x.model_dump() for x in passages("keep", "keep")],
            )
        else:
            if broken:
                (folder / "receipt.json").write_text("{")
                raise RuntimeError("timeout")
            assert not images
            assert "SECRET" not in prompt
            assert "先核对姓名" in prompt and "再核对号码" in prompt
            answer = {
                "readings": [
                    dict(block="b1", burden="infer", retelling="核对姓名", reason="缺对象"),
                    dict(block="b2", burden="reread", retelling="再核对号码", reason="需回看"),
                ]
            }
        judge.save(folder / "answer.json", answer)
        judge.save(folder / "receipt.json", dict(usage=dict(totalTokens=100)))

    monkeypatch.setattr(judge.shutil, "which", lambda _: str(tmp_path / "fake/bin/pi"))
    monkeypatch.setattr(judge, "invoke", fake)
    blocks = {
        **BLOCKS,
        "b1": dict(**BLOCKS["b1"], source_units="SECRET-ID"),
        "g1": {"text": "SECRET-FIGURE"},
    }
    req = dict(
        REQ,
        blocks=blocks,
        checks={"readability.flow": "衔接"},
        shots=["s.png"],
        actual={"u": "SECRET"},
        reference={"ref:u": "SECRET"},
        candidates={"b1": "SECRET"},
    )
    _, errors, receipt, q = judge.grade(req, tmp_path, tmp_path, {"model": "fake"}, {})
    if broken:
        assert errors and q["axes"]["readability"]["score"] is None
        assert q["axes"]["style"]["raw"] is None
        assert q["axes"]["readability"]["items"][0]["score"] == 4
        return
    assert not errors and len(calls) == 2 and "SECRET" in calls[0]
    assert receipt["reader"]["usage"]["totalTokens"] == 100
    assert q["axes"]["readability"]["reader_score"] == 3
    assert q["axes"]["readability"]["score"] == pytest.approx(10 / 3)
    assert judge.load(tmp_path / "reader/request.json") == dict(
        body={k: b["text"] for k, b in BLOCKS.items()}, sample=list(BLOCKS)
    )


@pytest.mark.parametrize("defect", ["missing", "duplicate", "empty", "other", "interrupted"])
def test_bad_reader_is_not_a_pass(tmp_path, monkeypatch, defect):
    def fake(sdk, folder, *args):
        if defect == "interrupted":
            raise RuntimeError("failure")
        entry = dict(block="b1", burden="direct", retelling="复述", reason="理由")
        second = {**entry, "block": "b2"}
        rows = {
            "missing": [entry],
            "duplicate": [entry, entry],
            "empty": [entry, dict(second, reason=" ")],
            "other": [entry, dict(second, block="b3")],
        }[defect]
        judge.save(folder / "answer.json", dict(readings=rows))

    monkeypatch.setattr(judge, "invoke", fake)
    q, _ = assess(ratings(), REQ, [check(), check("readability.flow")], passages("keep", "keep"))
    assert judge.check_reading(REQ, tmp_path, {}, None, q, {})
    assert q["axes"]["readability"]["score"] is None and q["axes"]["style"]["score"] == 4
