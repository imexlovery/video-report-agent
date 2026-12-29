"""Offline regression tests for the standalone report evaluation workflow."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from video_report_agent.report_eval import generate, judge
from video_report_agent.report_eval.__main__ import export, import_results, main, normalize
from video_report_agent.report_eval.browser import inspect, references, render
from video_report_agent.report_eval.calibration import calibrate, stability
from video_report_agent.report_eval.focus import literal_reading, prepare
from video_report_agent.report_eval.judge import load, material, request, save, validate_answer

ROOT = Path(__file__).parents[1] / "evals/report-review"
SMOKE = ROOT / "benchmark-smoke"
VIDEO = ROOT / "video-smoke"


def test_saved_runs_independent_and_safe(tmp_path):
    path = tmp_path / "source"
    path.mkdir()
    (path / "report.html").write_text("""<!doctype html><meta name="viewport" content="width=900">
        <main style="width:820px"><h1>标题</h1>
        <nav>本文如下</nav><p data-source-units="unit-1">讲<strong>者</strong>说，文字。</p>
        <details><summary>视频简介</summary>本文将</details>
        <figure><svg width="200" height="65"><text x="182" y="30">重复图题</text></svg>
        <figcaption>重复图题</figcaption></figure>
        <img src="assets/lost.png" width="100" height="100"></main>
        <script>document.title="仅浏览器"</script>""")
    (path / "transcript.md").write_text("[unit-1 | 1–3s] 文字。")
    out = tmp_path / "out"
    assert main(["--run", str(path), "--output", str(out)]) == 1
    assert sorted(f.name for f in path.iterdir()) == ["report.html", "transcript.md"]
    row = load(out / "results.json")[0]
    assert not row["errors"]
    assert row["scope"] == "browser"
    assert row["expected_rounds"] == 1
    checks = row["reviews"][0]["checks"]
    pairs = {(f["check"], f["status"]) for f in row["rules"]}
    assert {
        ("visual.mobile", "pass"),
        ("visual.edge", "review"),
        ("visual.broken", "fail"),
        ("relation.caption", "review"),
    } <= pairs
    folder = out / row["folder"]
    data = load(folder / "render.json")
    assert data["views"]["mobile"]["width"] == 900
    assert {s["view"] for s in data["shots"]} == {"desktop", "mobile"}
    assert all((folder / s["file"]).is_file() for s in data["shots"])
    req = load(folder / "request.json")
    assert sorted(c["check"] for c in checks) == sorted(req["checks"])
    assert all(c["status"] == "review" for c in checks)
    assert req["candidates"] == {"b2": ["possible_third_person_narration"]}
    assert "diagram.g1" in req["checks"] and "relation.g1" in req["checks"]
    assert not any("本文" in b["text"] for b in req["blocks"].values())


def test_real_viewport_with_seeded_defect(tmp_path):
    data = render(SMOKE / "faulty/report.html", tmp_path)
    rows = inspect(data, material(SMOKE / "faulty")["actual"], "standard")
    assert any(c["check"] == "visual.mobile" and c["status"] == "fail" for c in rows)
    assert not any(c["check"] == "visual.desktop" and c["status"] == "fail" for c in rows)


def test_no_reference_confusion_and_no_label_leakage(tmp_path):
    case = load(VIDEO / "manifest.json")["cases"][0]
    case["checkpoints"][0]["human_status"] = "SECRET_LABEL"
    source = material(VIDEO / "transcript")
    data = dict(
        blocks={"b1": dict(text="先启动计时器", y=0)}, shots=[], views={"desktop": {"notes": []}}
    )
    req = request(data, source, case, judge.references(case, VIDEO))
    assert req["actual"]["unit-1"] != req["reference"]["ref:unit-1"]
    assert "SECRET_LABEL" not in json.dumps(req)
    assert not any(k in req for k in ["variant", "run", "expected", "human_status"])
    case["checkpoints"][0]["evidence"][0]["quote"] = "伪造"
    with pytest.raises(ValueError, match="引文"):
        judge.references(case, VIDEO)
    assert list(references("unit-1–unit-3,unit-7")) == ["unit-1", "unit-2", "unit-3", "unit-7"]


def finding(**kw):
    return {
        **dict(
            check="fidelity.logic",
            status="fail",
            severity="major",
            reason="顺序颠倒",
            block="b1",
            quote="先启动计时器",
            shot="",
            input_status="unknown",
            source=[dict(id="unit-1", quote="先记录温度")],
        ),
        **kw,
    }


def grade(*rows, key="fidelity.logic"):
    req = dict(
        checks={key: "顺序"},
        actual={"unit-1": "先记录温度"},
        reference={"ref:unit-1": "先启动计时器"},
        blocks={"b1": {"text": "先启动计时器"}},
        shots=["desktop-01.png", "mobile-01.png"],
    )
    return validate_answer({"findings": rows}, req, {"order": {"ref:unit-1": ""}})


@pytest.mark.parametrize(
    "bad",
    [
        {"quote": "错引"},
        {"block": "b2"},
        {"quote": " "},
        {"source": []},
        {"source": [{"id": "unit-1", "quote": "启动"}]},
        {"source": [{"id": "ref:unit-1", "quote": "先启动计时器"}]},
        {"severity": "none"},
        {"shot": "fake.png"},
        {"reason": ""},
    ],
)
def test_invalid_evidence_never_passes(bad):
    items, errors = grade(finding(**bad))
    assert errors and items[0]["status"] == "review"


def test_missing_contradictory_and_duplicate_answers():
    assert grade()[1]
    assert grade(finding(), finding(status="pass", severity="none"))[1]
    assert len(grade(finding(), finding())[0]) == 1
    assert grade(finding(check="video.order"), key="video.order")[1]
    key = "visual.layout"
    positive = finding(check=key, shot="desktop-01.png", status="pass", severity="none")
    negative = finding(check=key, shot="mobile-01.png")
    rows, errors = grade(positive, negative, key=key)
    assert not errors and len(rows) == 2
    assert grade(positive, finding(check=key, shot="desktop-01.png"), key=key)[1]


def test_mixed_transcripts_and_setting_drift_rejected(tmp_path):
    spec = load(VIDEO / "manifest.json")
    case = spec["cases"][0]
    normalize(spec, VIDEO)
    case["variants"][1]["video_id"] = "another"
    with pytest.raises(ValueError, match="视频来源"):
        normalize(spec, VIDEO)
    a, b = case["variants"]
    b.pop("video_id")
    case["axis"] = "fixed"
    b.pop("native")
    b["run"] = str(SMOKE / "positive")
    with pytest.raises(ValueError, match="不同"):
        normalize(spec, VIDEO)
    b["run"] = a["run"]
    case["vary"] = ["model"]
    with pytest.raises(ValueError, match="非实验变量"):
        normalize(spec, VIDEO)
    b["settings"] = a["settings"]
    normalize(spec, VIDEO)
    b["name"] = a["name"]
    with pytest.raises(ValueError, match="重复"):
        normalize(spec, VIDEO)


def test_focus_extraction_keeps_expected_hidden():
    spec = dict(
        check="style.ai",
        units=["unit-1"],
        criterion="措辞",
        anchor="内容",
        extract=dict(question="用什么人称", choices=["甲", "乙"], value="甲"),
    )
    b = {"text": "内容", "y": 0}
    data = dict(blocks={"b1": b}, shots=[])
    req = dict(checks={"style.ai": ""}, actual={"unit-1": "内容"}, blocks=data["blocks"])
    spec["severity"] = "minor"
    before = prepare(spec, data, req)[0]
    spec["extract"]["value"] = "乙"
    assert prepare(spec, data, req)[0] == before
    spec["extract"]["literals"] = {"甲": ["大于 1"], "乙": ["≥1"]}
    assert literal_reading(spec["extract"], "大于1") == "甲"
    for x in ("大于1，≥1", "未知"):
        assert literal_reading(spec["extract"], x) == "无法判断"
    data["blocks"]["b2"] = b
    with pytest.raises(ValueError, match="唯一"):
        prepare(spec, data, req)


def sample():
    checks = [{**finding(), "origin": "focus"}]
    rv = dict(checks=checks, errors=[], round=1)
    return dict(
        case="a",
        variant="b",
        repeat=1,
        rules=[],
        scope="focus",
        blocks={"b1": {"text": "先启动计时器"}, "b2": {"text": "另一个问题"}},
        reviews=[rv, dict(deepcopy(rv), round=2)],
    )


def test_calibration_uses_location_and_reading_and_separates_errors():
    r = sample()
    e = dict(case="a", variant="b", check="fidelity", want="fail", anchor="先启动")
    assert calibrate([r], [e])["counts"] == {"match": 2}
    assert calibrate([r], [dict(e, anchor="另一个")])["counts"] == {"invalid": 2}
    assert calibrate([r], [dict(e, reading="甲")])["counts"] == {"misread": 2}
    assert calibrate([r], [dict(e, want="pass")])["counts"] == {"false_positive": 2}
    assert stability([r])["same"] == 1
    r["reviews"][1]["checks"][0]["severity"] = "critical"
    assert stability([r])["same"] == 0
    r["reviews"][1]["checks"][0]["status"] = "pass"
    assert calibrate([r], [e])["counts"] == {"match": 1, "miss": 1}
    r["reviews"][1]["checks"][0]["status"] = "review"
    assert calibrate([r], [e])["counts"] == {"match": 1, "unresolved": 1}
    assert calibrate([], [e])["counts"] == {"invalid": 1}


def test_existing_results_keep_failed_and_usage_and_escape(tmp_path):
    save(
        tmp_path / "results.json",
        [
            dict(
                case="</script><script>alert(1)</script>",
                variant="one",
                run="missing",
                status="failed",
                generation_seconds=58,
                usage={"tokens": 23},
            )
        ],
    )
    spec = import_results([("experiment", tmp_path)])
    v = spec["cases"][0]["variants"][0]
    assert v["usage"]["tokens"] == 23
    path = tmp_path / "report"
    assert main(["--results", "experiment=" + str(tmp_path), "--output", str(path)]) == 2
    assert load(path / "results.json")[0]["errors"]
    assert export(path) == 2
    assert "</script><script>alert" not in (path / "index.html").read_text()


def test_native_adapter_gets_video_without_reference_and_no_fake_transcript(tmp_path):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"synthetic video contract")
    adapter = tmp_path / "adapter"
    adapter.write_text("""#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
scratch=Path(os.environ["VREPORT_EVAL_TMP"])
(scratch/"clip.mp4").write_bytes(b"clip")
Path("scratch.txt").write_text(str(scratch))
payload=json.load(sys.stdin)
assert set(payload)=={'video','output','type','settings'}
assert Path(payload["video"]).read_bytes()==b"synthetic video contract"
Path("report.html").write_text('<p>风扇</p>')
if payload['type']=='pipeline':
    Path('transcript.md').write_text('[unit-1 | 0–1s] 风扇')
Path("generation.json").write_text(json.dumps(dict(status="complete",usage={"tokens":123})))
""")
    adapter.chmod(0o700)
    case = load(VIDEO / "manifest.json")["cases"][0]
    case.update(
        video="video.mp4",
        reference=str(VIDEO / "reference.md"),
        variants=[dict(name=t, generate={"type": t}) for t in ("native", "pipeline")],
    )
    manifest = tmp_path / "suite.json"
    save(manifest, dict(cases=[case]))
    out = tmp_path / "out"
    args = ["--manifest", str(manifest), "--adapter", str(adapter), "--output", str(out)]
    with pytest.raises(ValueError, match="generate"):
        normalize(load(manifest), tmp_path)
    assert not out.exists()
    assert main([*args, "--generate"]) == 1
    scratch_dirs = {Path(f.read_text()) for f in out.rglob("scratch.txt")}
    assert len(scratch_dirs) == 2 and not any(d.exists() for d in scratch_dirs)
    assert video.read_bytes() == b"synthetic video contract"
    n, p = load(out / "results.json")
    assert n["generation"]["usage"]["tokens"] == 123
    assert not n["has_input"] and p["has_input"]
    assert "fidelity.logic" not in n["titles"] and "video.order" in n["titles"]
    assert "fidelity.logic" in p["titles"] and "video.order" in p["titles"]


def test_pi_generation_uses_declared_settings_without_touching_source(tmp_path, monkeypatch):
    class Fake:
        def __init__(self, **kwargs):
            assert kwargs["thinking"] == "high"
            assert kwargs["skill_dir"] == tmp_path / "skill"

        async def run(self, run):
            assert (run / "transcript.md").read_text() == "冻结校正"
            from video_report_agent.task_container import stage_inputs

            for location in (run, stage_inputs(run)):
                assert (location / "visual/observations.jsonl").read_text() == observation
                assert not (location / "visual-observations.jsonl").exists()
            assert load(run / "input.json")["term_correction"] is False
            (run / "report.html").write_text("<p>生成测试</p>")

    monkeypatch.setattr(generate, "PiRunner", Fake)
    material_dir = tmp_path / "frozen"
    material_dir.mkdir()
    save(material_dir / "input.json", dict(term_correction=True, visual_enhancement=True))
    observation = '{"frame_id":"test","text":"画面"}'
    (material_dir / "visual-observations.jsonl").write_text(observation)
    (material_dir / "transcript.md").write_text("原始")
    (material_dir / "transcript.corrected.md").write_text("冻结校正")
    frozen = {p.name: p.read_bytes() for p in material_dir.iterdir()}
    v = dict(generate=dict(type="pi", material="frozen", skill_dir="skill"))
    row = dict(
        settings=dict(provider="local", model="mock", thinking="high"), generation={}, case="n"
    )
    run = generate.produce(v, tmp_path, tmp_path, row, None, None)
    assert (run / "report.html").is_file()
    assert row["generation"]["status"] == "complete"
    assert {p.name: p.read_bytes() for p in material_dir.iterdir()} == frozen
    assert not (run / "transcript.md").samefile(material_dir / "transcript.corrected.md")


def test_anchor_must_match_the_actual_issue_not_another_sentence():
    r = sample()
    r["scope"] = "full"
    r["titles"] = {"fidelity.logic": "顺序"}
    for review in r["reviews"]:
        review["receipt"] = {"status": "validated"}
    r["blocks"]["b1"]["text"] = "先启动计时器。利率是30%。"
    e = dict(case="a", variant="b", check="fidelity", want="fail")
    assert calibrate([r], [dict(e, anchor="利率")])["counts"] == {"miss": 2}
    assert calibrate([r], [dict(e, block="b2")])["counts"] == {"miss": 2}
    no_reading = dict(e, block="b2", want="pass", reading="30%")
    assert calibrate([r], [no_reading])["counts"] == {"invalid": 2}
    r["scope"] = "browser"
    for a in r["reviews"]:
        a["checks"][0].update(origin="judge", status="review")
    assert calibrate([r], [dict(e, want="review")])["counts"] == {"invalid": 2}


def test_stability_counts_input_attribution_and_different_quotes():
    r = sample()
    r["reviews"][1]["checks"][0]["input_status"] = "present"
    assert not stability([r])["same"]
    r = sample()
    r["reviews"][1]["checks"][0]["quote"] = "另一处引用"
    assert not stability([r])["same"]


def test_source_and_setting_conflicts_checked_before_generation(tmp_path):
    for name in ("A", "B"):
        run = tmp_path / name
        run.mkdir()
        (run / "transcript.md").write_text("[unit-1 | 0–5s] 相同输入")
        save(run / "input.json", dict(video_id="one", diagrams=name == "A"))

    def suite():
        return {
            "cases": [
                dict(
                    id="x",
                    vary=["model"],
                    variants=[
                        dict(name=n, run=n, settings=dict(model=n, thinking="low"))
                        for n in ("A", "B")
                    ],
                )
            ]
        }

    with pytest.raises(ValueError, match="diagrams"):
        normalize(suite(), tmp_path)
    save(tmp_path / "B/input.json", dict(video_id="two", diagrams=True))
    with pytest.raises(ValueError, match="视频标识"):
        normalize(suite(), tmp_path)
    save(tmp_path / "B/input.json", dict(video_id="one", diagrams=True))
    save(tmp_path / "B/evaluation.json", dict(settings=dict(thinking="high")))
    with pytest.raises(ValueError, match="thinking"):
        normalize(suite(), tmp_path)


def test_figure_requires_matching_screenshot_and_caption_context():
    data = dict(
        views={"desktop": {"notes": []}},
        blocks={
            "b1": dict(text="上文解释", y=200),
            "g1": dict(text="图片标题", y=850, height=200),
            "b2": dict(text="下文解释", y=1120),
        },
        shots=[
            {"file": "desktop-0.png", "view": "desktop", "y": 0, "height": 900},
            {"file": "desktop-1.png", "view": "desktop", "y": 800, "height": 900},
        ],
    )
    req = request(data, material(SMOKE / "positive"), {}, ({}, {}))
    assert req["blocks"]["g1"]["shots"] == ["desktop-1.png"]
    item = finding(
        check="relation.g1", quote="图片标题", block="g1", shot="desktop-0.png", source=[]
    )
    with pytest.raises(ValueError, match="覆盖"):
        judge.validate(judge.Finding(**item), req, {})
    item["shot"] = "desktop-1.png"
    judge.validate(judge.Finding(**item), req, {})
    spec = dict(
        check="relation",
        anchor="图片标题",
        units=["unit-1"],
        severity="major",
        criterion="图文关系",
    )
    prompt, _ = prepare(spec, data, req)
    assert "上文解释" in prompt and "下文解释" in prompt


def test_local_reference_membership_must_be_exact():
    b = dict(text="顺序", y=0)
    data = dict(blocks={"b1": b}, shots=[])
    req = dict(
        checks={"video.order": "对照 ref:unit-10"},
        blocks=data["blocks"],
        reference={"ref:unit-1": "甲", "ref:unit-10": "乙"},
        links={"order": ["ref:unit-10"]},
    )
    spec = dict(check="video.order", anchor="顺序", criterion="顺序", severity="major")
    for ids in (["ref:unit-1"], ["ref:unit-10", "ref:unit-1"]):
        with pytest.raises(ValueError, match="对应参考"):
            prepare(dict(**spec, units=ids), data, req)


def test_comparison_clamps_page_after_locating_different_viewport(tmp_path):
    from playwright.sync_api import sync_playwright

    # Three desktop slices versus a single mobile slice.
    row = sample()
    row.update(
        settings={},
        generation={},
        folder="local",
        errors=[],
        checkpoints=[],
        shots=[dict(file="d" + str(i), view="desktop", y=i * 800, height=900) for i in range(3)]
        + [dict(file="m", view="mobile", y=0, height=900)],
    )
    for a in row["reviews"]:
        a["receipt"] = {}
        a["checks"][0]["shot"] = "m"
    save(tmp_path / "results.json", [row, dict(row, variant="other")])
    save(tmp_path / "profile.json", {})
    export(tmp_path)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto((tmp_path / "index.html").as_uri())
        page.get_by_text("同源对照", exact=True).first.click()
        for _ in range(2):
            page.get_by_text("下一张", exact=True).last.click()
        page.get_by_text("报告评审", exact=True).first.click()
        page.get_by_text("定位截图", exact=True).first.click()
        page.get_by_text("同源对照", exact=True).first.click()
        assert not errors
        assert page.locator(".mobile img").count() == 2
        browser.close()


@pytest.mark.parametrize("missing", ["cases", "reviews", "checks"])
def test_export_cannot_pass_without_a_review(tmp_path, missing):
    row = dict(sample(), scope="full", has_input=True, errors=[])
    row["reviews"] = [] if missing == "reviews" else [dict(round=1, checks=[], errors=[])]
    save(tmp_path / "results.json", [] if missing == "cases" else [row])
    save(tmp_path / "profile.json", {})
    assert export(tmp_path) == 1


def test_calibration_does_not_pick_a_winner_from_duplicate_inputs():
    row = sample()
    expected = dict(case="a", variant="b", check="fidelity", want="fail")
    assert calibrate([row, deepcopy(row)], [expected])["counts"] == {"invalid": 1}


def test_invalid_evidence_is_not_a_successful_calibration():
    row = sample()
    row["reviews"][0]["errors"] = ["引文无法定位"]
    expected = dict(case="a", variant="b", check="fidelity", want="fail")
    assert calibrate([row], [expected])["counts"] == {"invalid": 1, "match": 1}


@pytest.mark.parametrize("defect", ["invalid", "gap", "duplicate", "partial", "truncated", "none"])
def test_full_export_requires_complete_review_evidence(tmp_path, defect):
    row = dict(sample(), scope="full", has_input=True, errors=[], titles={"fidelity.logic": "顺序"})
    for review in row["reviews"]:
        review["receipt"] = dict(status="validated", stop_reason="stop")
        review["checks"][0].update(status="pass", severity="none", origin="judge")
    if defect == "invalid":
        row["reviews"][0]["receipt"]["status"] = "invalid"
    elif defect == "gap":
        row["reviews"].pop(0)
    elif defect == "duplicate":
        row["reviews"][1]["round"] = 1
    elif defect == "truncated":
        row["expected_rounds"] = 3
    elif defect == "partial":
        row["titles"]["fidelity.numbers"] = "数字"
    save(tmp_path / "results.json", [row])
    save(tmp_path / "profile.json", {})
    assert export(tmp_path) == (0 if defect == "none" else 1)
    if defect == "none":
        save(tmp_path / "results.json", [row, deepcopy(row)])
        assert export(tmp_path) == 1
    expected = dict(case="a", variant="b", check="fidelity.logic", want="pass")
    result = calibrate([row], [expected])
    assert result["counts"].get("invalid", 0) == {
        "invalid": 1, "gap": 1, "duplicate": 2, "partial": 2, "truncated": 2, "none": 0
    }[defect]
    assert [item["round"] for item in result["items"]] == [r["round"] for r in row["reviews"]]


def test_export_requires_every_planned_variant_and_repeat(tmp_path):
    row = dict(sample(), scope="full", has_input=True, errors=[], titles={"fidelity.logic": "顺序"})
    for review in row["reviews"]:
        review["receipt"] = dict(status="validated", stop_reason="stop")
        review["checks"][0].update(status="pass", severity="none", origin="judge")
    save(tmp_path / "profile.json", {})
    plan = dict(cases=[dict(id="a", variants=[dict(name="b"), dict(name="b", repeat=2)])])
    save(tmp_path / "manifest.json", plan)
    save(tmp_path / "results.json", [row])
    assert export(tmp_path) == 1
    save(tmp_path / "results.json", [row, dict(row, repeat=3)])
    assert export(tmp_path) == 1
    save(tmp_path / "results.json", [row, dict(row, repeat=2)])
    assert export(tmp_path) == 0


def test_case_must_have_matching_labels_before_judging(tmp_path, monkeypatch):
    from video_report_agent.report_eval import __main__ as cli

    expected = tmp_path / "labels.json"
    save(expected, [dict(case="unselected", variant="a", check="fidelity", want="pass")])
    monkeypatch.setattr(cli, "evaluate", lambda *a: pytest.fail("must not spend review budget"))
    out = tmp_path / "eval"
    assert main(["--manifest", str(SMOKE / "manifest.json"), "--case", "positive",
                 "--expected", str(expected), "--output", str(out)]) == 2
    assert not out.exists()


def test_failed_generation_receipt_overrules_summary(tmp_path, monkeypatch):
    from video_report_agent.report_eval import runner

    run = tmp_path / "run"
    run.mkdir()
    (run / "report.html").write_text("<h1>旧稿</h1>")
    save(run / "evaluation.json", dict(status="failed"))
    save(tmp_path / "results.json", [dict(case="a", variant="b", run="run", status="complete")])
    monkeypatch.setattr(runner, "render", lambda *a: pytest.fail("stale draft"))
    out = tmp_path / "eval"
    assert main(["--results", "batch=" + str(tmp_path), "--output", str(out)]) == 2
    row, = load(out / "results.json")
    assert row["generation"]["status"] == "failed"
    assert row["errors"] and not row["reviews"]


def test_stability_excludes_duplicate_or_invalid_review():
    r = sample()
    r["reviews"][1]["round"] = 1
    assert stability([r])["excluded"] == 1
    r = dict(sample(), scope="full", titles={"fidelity.logic": "顺序"})
    for review in r["reviews"]:
        review["receipt"] = dict(status="validated", stop_reason="stop")
    assert stability([r])["same"] == 1
    r["reviews"][1]["receipt"]["status"] = "invalid"
    assert stability([r])["excluded"] == 1


def test_review_is_not_proof_that_actual_input_contained_fact():
    row = finding(check="video.order", status="review", severity="none",
                  source=[], input_status="present")
    assert grade(row, key="video.order")[1]
    row.update(input_status="unknown")
    assert not grade(row, key="video.order")[1]


def test_only_content_figures_are_graded(tmp_path):
    report = tmp_path / "report.html"
    report.write_text('<div class="brand"><svg aria-hidden="true"></svg></div>'
                      '<main><p>正文</p><svg><text>内容图</text></svg></main>')
    data = render(report, tmp_path)
    assert [k for k in data["blocks"] if k.startswith("g")] == ["g1"]
    assert "内容图" in data["blocks"]["g1"]["text"]


def test_legacy_html_uses_adjacent_transcript(tmp_path):
    (tmp_path / "report.html").write_text("<p>正文</p>")
    (tmp_path / "transcript.md").write_text("[unit-1 | 0–5s] 事实")
    evidence = [dict(unit_id="unit-1", quote="事实")]
    case = dict(id="a", run="report.html",
                checkpoints=[dict(id="q", criterion="来源", evidence=evidence)])
    normalize(dict(cases=[case]), tmp_path)
    assert Path(case["reference"]) == tmp_path / "transcript.md"


@pytest.mark.parametrize(
    "name", ["ocr.jsonl", "visual-observations.jsonl", "visual/observations.jsonl"]
)
def test_no_credit_for_sources_pi_cannot_consume(tmp_path, name):
    save(tmp_path / "input.json", dict(visual_enhancement=False))
    (tmp_path / "transcript.md").write_text("转写")
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_text('{"id":"ocr-1","text":"画面"}')
    settings = dict(provider="local", model="mock", thinking="high")
    variant = dict(name="one", generate=dict(type="pi", material="."), settings=settings)
    spec = dict(cases=[dict(id="a", variants=[variant])])
    with pytest.raises(ValueError, match="冻结"):
        normalize(spec, tmp_path, generate=True)


def test_case_filter_intersects_actual_variant_and_repeat(tmp_path, monkeypatch):
    from video_report_agent.report_eval import __main__ as cli

    monkeypatch.setattr(cli, "evaluate", lambda *a: pytest.fail("no matching case"))
    labels = tmp_path / "labels.json"
    save(labels, [
        dict(case="absent", variant="a", check="fidelity", want="pass"),
        dict(case="positive", variant="nonexistent", check="fidelity", want="pass"),
    ])
    assert main(["--manifest", str(SMOKE / "manifest.json"), "--case", "positive",
                 "--case", "absent", "--expected", str(labels), "--output", str(tmp_path / "out")
                 ]) == 2


@pytest.mark.parametrize("missing", ["model", "stop_reason"])
def test_current_reviews_require_complete_judge_identity(tmp_path, missing):
    row = dict(sample(), scope="full", has_input=True, errors=[], titles={"fidelity.logic": "顺序"})
    for r in row["reviews"]:
        r["receipt"] = dict(status="validated", model="test", stop_reason="stop")
        del r["receipt"][missing]
        r["quality"] = dict(version=2)
        r["checks"][0].update(status="pass", severity="none", origin="judge")
    save(tmp_path / "profile.json", {})
    save(tmp_path / "results.json", [row])
    assert export(tmp_path) == 1
    assert stability([row])["excluded"] == 1
    expected = dict(case="a", variant="b", check="fidelity.logic", want="pass")
    assert calibrate([row], [expected])["counts"] == {"invalid": 2}
