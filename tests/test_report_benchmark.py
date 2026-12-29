"""Synthetic offline V3 receipts. No service, model or private data required."""

import csv
import json
from copy import deepcopy

import pytest
from playwright.sync_api import sync_playwright

from video_report_agent.report_eval.__main__ import main
from video_report_agent.report_eval.benchmark import analyze, public
from video_report_agent.report_eval.blind import agreement
from video_report_agent.report_eval.calibration import stability
from video_report_agent.report_eval.observations import media_info, tokens
from video_report_agent.report_eval.reliability import mark_pairs, reliability


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def usage(n=100):
    return dict(input_tokens=n, cached_input_tokens=20, output_tokens=15, reasoning_output_tokens=5)


def run(root, folder="a", case="sample", route="text", plus=False, **changes):
    base = root / ("plus/runs" if plus else "jobs") / folder
    data = dict(
        case=case,
        route=route,
        model="model",
        effort="medium",
        inputs={"transcript": "t"},
        status="complete",
        usage=usage(),
        elapsed=12,
        attempt=1,
    )
    data.update(changes)
    save(base / "result.json", data)
    (base / "report.html").write_text("<h1>文章</h1><p>正文</p>")
    (base / "task.txt").write_text("写文章")
    return base


def log(root, file, events):
    path = root / "logs" / file
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return path


def turn(n=100):
    return {"type": "turn.completed", "usage": usage(n)}


def test_granular_accounting_missing_zero_and_bad_subtotals():
    assert tokens(usage(), []) == dict(
        input=100, cached=20, fresh=80, output=15, reasoning=5, total=115
    )
    m = tokens(dict(input_tokens=0, output_tokens=0), [])
    assert m["total"] == 0 and m["fresh"] is m["reasoning"] is None
    bad = tokens(dict(usage(), cached_input_tokens=101, reasoning_output_tokens=16), [])
    assert bad["fresh"] is bad["reasoning"] is bad["cached"] is None and bad["total"] == 115
    assert tokens(dict(usage(), input_tokens=True), [])["total"] is None


def test_retry_logs_do_not_double_count_and_union_is_per_channel(tmp_path):
    root = tmp_path.resolve()
    base = run(root, folder="x-7", attempt=2, inputs={"video": "v"}, elapsed=0)
    save(base / "running.json", dict(status="running", attempt=2))
    log(root, "x-7-0.jsonl", [turn(30)])
    event = dict(
        type="item.completed",
        item=dict(
            tool="video_understanding.video_view",
            status="completed",
            arguments=dict(start=0, end=10, modalities=["audio"]),
        ),
    )
    page = deepcopy(event)
    page["item"]["arguments"]["cursor"] = "private"
    frame = deepcopy(event)
    frame["item"]["arguments"] = dict(start=5, end=12, modalities=["frames"])
    failed = deepcopy(frame)
    failed["item"].update(status="failed", arguments=dict(start=22, end=45))
    path = log(
        root, "x-7-1.jsonl", [dict(event, type="item.started"), event, page, frame, failed, turn()]
    )
    with path.open("a") as stream:
        stream.write("{")
    log(root, "unrelated-2.jsonl", [turn()])
    row = analyze(root, {}, [])["rows"][0]
    assert row["eligible"] and row["retries"] == 1
    assert row["metrics"] == dict(
        input=130, cached=40, fresh=90, output=30, reasoning=10, total=160, seconds=0
    )
    m = row["attempts"][1]["media"]
    assert (m["requests"], m["continuation"], m["failed"], m["distinct"]) == (4, 1, 1, 2)
    assert m["ranges"]["any"] == [[0, 12]]
    assert m["seconds"] == {"any": 12, "audio": 10, "frames": 7}
    assert m["pages"][1]["line"] == 3 and row["attempts"][-1]["lines"] == [6]
    assert row["warnings"] and "private" not in str(public(row))
    assert media_info([dict(start=4, end=3, ok=True)], False)["invalid"] == 1


def test_corrupt_incomplete_stale_failed_and_retry_with_no_receipt(tmp_path):
    root = tmp_path.resolve()
    run(root, folder="a", attempt=2, reads=[dict(start=1, end=5, ok=True)])
    save(root / "jobs/b/running.json", dict(case="other", route="text", status="running"))
    (run(root, folder="c") / "result.json").write_text("{")
    run(root, folder="d", status="failed")
    (run(root, folder="e") / "report.html").write_text("UNAVAILABLE")
    run(root, folder="f", case="different")
    log(root, "f-0.jsonl", [turn(101)])
    save(
        run(root, folder="g") / "running.json",
        dict(case="other", route="text", status="running", attempt=2),
    )
    rows = analyze(root, {}, [])["rows"]
    assert [r["state"] for r in rows] == [
        "complete",
        "running",
        "invalid",
        "failed",
        "invalid",
        "complete",
        "running",
    ]
    assert [r["eligible"] for r in rows] == [True] + [False] * 6
    assert rows[0]["metrics"]["total"] is None
    assert rows[0]["attempts"][-1]["media"]["continuation"] is None
    assert rows[5]["metrics"]["total"] == 115 and rows[5]["warnings"]


def test_equal_case_weight_repeats_model_boundaries_and_metric_intersection(tmp_path):
    root = tmp_path.resolve()
    run(root, "a", usage=usage(100))
    run(root, "b", route="text2", usage=usage(200), plus=True)
    run(root, "c", case="other", usage=usage(300))
    run(root, "d", model="two", usage=usage(50))
    run(root, "e", case="other", model="two", usage=None)
    run(root, "f", case="solo", model="two", usage=usage(800))
    run(root, "g", case="solo", model="two", effort="max")
    data = analyze(root, {"repeat_of": {"text2": "text"}}, [])
    assert len(data["schemes"]) == 3 and data["common"] == []
    assert data["schemes"][0]["metrics"]["input"]["mean"] == 225
    stats = data["samples"][0]["stats"]["input"]
    assert stats["n"] == 2 and stats["sd"] == pytest.approx(50 * 2**0.5)
    a = data["pairs"][0]["metrics"]
    assert a["total"]["delta"] == -100 and a["total"]["right"] == 65
    assert len(a["seconds"]["observations"]) == 2
    assert data["pairs"][1]["metrics"]["total"]["ratio"] is None


def test_conflicting_video_ids_and_repeated_inputs_are_not_matched(tmp_path):
    root = tmp_path.resolve()
    run(root, "a", inputs={"video": "one"})
    run(root, "b", route="v", inputs={"video": "two"})
    run(root, "c", case="other")
    run(root, "d", case="other", inputs={"transcript": "changed"})
    data = analyze(root, {}, [])
    assert data["blocked"] == ["样本 1"] and not data["common"]
    assert not data["pairs"][0]["metrics"]["input"]["observations"]
    assert not data["rows"][-1]["eligible"]


def test_common_overview_requires_a_shared_value_for_each_metric(tmp_path):
    root = tmp_path.resolve()
    run(root, "a")
    run(root, "b", model="two")
    run(root, "c", case="extra", usage=usage(900))
    run(root, "d", case="extra", model="two", usage=None)
    (root / "jobs/partial").mkdir()
    data = analyze(root, {}, [])
    assert len(data["schemes"]) == 2 and len(data["cases"]) == 2
    assert data["rows"][-1]["state"] == "invalid" and not data["rows"][-1]["scheme"]
    assert len(data["common"]) == len(data["common_by_metric"]["seconds"]) == 2
    assert data["common_by_metric"]["total"] == ["样本 1"]
    assert [s["common"]["metrics"]["total"]["mean"] for s in data["schemes"]] == [115, 115]
    assert data["schemes"][0]["metrics"]["total"]["mean"] == 515


def test_bad_subtotals_cannot_be_hidden_by_other_turns(tmp_path):
    root = tmp_path.resolve()
    run(root, usage=None)
    first = turn(10)
    first["usage"]["reasoning_output_tokens"] = 16
    log(root, "a-0.jsonl", [first, turn(100)])
    row = analyze(root, {}, [])["rows"][0]
    assert row["warnings"] and row["metrics"]["total"] == 140
    assert row["metrics"]["fresh"] is row["metrics"]["reasoning"] is None


def review(i, score):
    return dict(
        round=i,
        checks=[],
        errors=[],
        receipt=dict(status="validated", stop_reason="stop", model="judge"),
        quality=dict(version=2, axes={"style": {"score": score}}),
    )


def sample(variant, scores):
    return dict(
        case="case",
        variant=variant,
        scope="full",
        repeat=1,
        errors=[],
        reviews=[review(i, s) for i, s in enumerate(scores, 1)],
    )


def test_noise_uses_same_report_only_and_invalid_review_disqualifies_entire_pair():
    a, b = sample("a", [1, 2, 4]), sample("b", [3, 3, 4])
    b["reviews"][1]["errors"] = ["bad quote"]
    r = reliability([a, b])
    style = r["axes"]["style"]
    assert r["invalid"] == 1 and style["excluded"] == 1
    assert style["pairs"] == 4 and style["reports"] == 2
    assert style["mae"] == 1.5 and style["means"] == [2.5, 3.5]
    assert r["axes"]["visual"]["means"] == [None, None]
    assert stability([b])["excluded"] == 1
    b["reviews"][0]["receipt"]["status"] = "invalid"
    b["reviews"][2]["receipt"]["stop_reason"] = "length"
    assert reliability([a, b])["axes"]["style"]["means"] == [None, None]


def test_invalid_axis_duplicate_and_mixed_versions_have_no_paired_scores():
    rows = [sample("a", [6, 3, 4, 4]), sample("b", [1, 0, 0, 4])]
    a, b = rows[1]["reviews"][:2]
    a["quality"]["axes"]["style"]["invalid"] = True
    b["quality"]["version"] = 1
    rows[0]["reviews"][2]["round"] = 4
    result = reliability(rows)
    assert result["axes"]["style"]["used"] == []
    assert result["invalid"] == 3


def test_v2_pair_markers_keep_legacy_separate_and_agree_with_v3():
    rows = [sample("a", [1, 2, 3]), sample("b", [2, 4, 5])]
    for r in rows:
        r["reviews"][0]["quality"]["version"] = 1
    rows[1]["reviews"][1]["receipt"]["model"] = "other"
    mark_pairs(rows)
    assert all(not r["reviews"][0]["pair_axes"] for r in rows)
    assert rows[1]["reviews"][1]["pair_judge"] != rows[0]["reviews"][1]["pair_judge"]
    assert reliability(rows)["axes"]["style"]["means"] == [3, 5]
    for r in rows:
        r["reviews"] = r["reviews"][:1]
    mark_pairs(rows)
    assert all(r["reviews"][0]["pair_axes"] == ["style"] for r in rows)


def test_blind_mapping_ties_disagreement_and_bad_citation(tmp_path):
    root = tmp_path.resolve()
    run(root, "left", route="a")
    run(root, "right", route="b")
    for i, (order, pick) in enumerate(
        [("ab", ["L"]), ("ba", ["R"]), ("ba", ["L", "R"]), ("ab", []), ("ab", ["R"])]
    ):
        dest = root / "plus/judge" / str(i)
        (dest / "blind").mkdir(parents=True)
        (dest / "blind/source.txt").write_text("[unit-000001 | 0-2s] 依据")
        mapping = dict(zip("LR", order, strict=True))
        reports = {}
        for key in mapping:
            (dest / f"blind/{key}.txt").write_text("文章\n正文")
            reports[key] = dict(
                read="顺畅",
                facts="需核实" if i == 1 else "未见硬伤",
                source="unit-000001",
                quote="不存在" if i == 4 else "正文",
            )
        save(
            dest / "result.json",
            dict(
                case="sample",
                mapping=mapping,
                status="complete",
                answer=dict(pick=pick, reports=reports),
            ),
        )
    group = analyze(root, {}, [])["judges"][0]
    assert group["order"] == "左右已交换" and group["result"] == "分歧"
    assert (group["valid"], group["ties"], group["none"], group["invalid"]) == (4, 1, 1, 1)
    assert agreement(group["rounds"][:2])["result"] == "一致"
    assert len(group["differences"]) == 2 and not group["rounds"][-1]["pick"]
    assert agreement(group["rounds"][:1])["result"] == "未复判"
    run(root, "left", route="a", video_id="one")
    run(root, "right", route="b", video_id="two")
    conflicted = analyze(root, {}, [])["judges"][0]
    assert not conflicted["valid"] and conflicted["rounds"][0]["excluded"] == "视频标识冲突"


def test_ballot_must_match_the_mapped_drafts_and_provider(tmp_path):
    root = tmp_path.resolve()
    mapping = {"A": "first", "B": "second"}
    for tag, route in mapping.items():
        folder = run(root, route, route=route)
        (folder / "report.html").write_text(
            f'<h1>文{tag}</h1><p class="meta">来源</p><p>共同<strong>句</strong></p>'
            '<script>irrelevant</script><footer>页脚</footer>'
        )
    for i, provider in enumerate(("one", "two", "one")):
        folder = root / "plus/judge" / str(i)
        blind = folder / "blind"
        blind.mkdir(parents=True)
        (blind / "source.txt").write_text("[unit-1 | 0-2s] 转写")
        for tag, article in zip("AB", "BA" if i == 2 else "AB", strict=True):
            (blind / f"{tag}.txt").write_text(f"文{article}\n共同 句")
        answer = dict(
            pick=["A"],
            reports={tag: dict(read="顺畅", facts="未见硬伤", source="unit-1", quote="共同")
                     for tag in mapping},
        )
        save(folder / "result.json", dict(
            case="sample", mapping=mapping, status="complete", answer=answer,
            provider=provider, model="same-model", effort="max",
        ))
    snapshot = analyze(root, {}, [])
    first, second = snapshot["judges"]
    assert first["valid"] == second["valid"] == 1
    assert first["invalid"] == 1 and not first["rounds"][-1]["pick"]
    assert "共同" not in json.dumps(snapshot, ensure_ascii=False)


def test_snapshot_privacy_csv_and_refuse_unsafe_output(tmp_path):
    root = tmp_path / "experiment"
    out = tmp_path / "snapshot"
    danger = "</script><img src=x onerror=alert(1)>"
    f = run(root, case=" =SUM(1,2)", model="/Users/private", route=danger)
    (f / "task.txt").write_text("personal-name mail@example.org")
    (f / "report.html").write_text("<h1>my-secret</h1><script>window.evil=true</script>" + danger)
    (root / "jobs/link").symlink_to(f, target_is_directory=True)
    save(root / "checks/index.json", {"a": dict(rc=1, shots=2, flags=[], errors="[]", blocks=4)})
    (root / "audit/sample").mkdir(parents=True)
    (root / "audit/sample/notes.txt").write_text("personal-name")
    args = ["summarize", str(root), "--output", str(out)]
    assert main(args) == 0
    html = (out / "index.html").read_text()
    for private in ("personal-name", "/Users/", "my-secret", "@example", danger, "SUM(1,2)"):
        assert private not in html
    rows = list(csv.DictReader((out / "runs.csv").open(encoding="utf-8-sig")))
    assert len(rows) == 1 and rows[0]["case"].startswith("'") and rows[0]["visual"] == "已渲染"
    data = json.loads((out / "summary.json").read_text())
    assert data["rows"][0]["trace"]["folder"] == "jobs/a"
    assert data["history"] == data["judges"] == []
    assert main(args) == 2 and main([*args, "--refresh"]) == 0
    assert main(["summarize", str(root), "--output", str(root / "export")]) == 2
    save(tmp_path / "guide.json", {"summary": "取自 /Users/unsafe/file.txt"})
    assert main([*args, "--refresh", "--guide", str(tmp_path / "guide.json")]) == 2
    (out / "runs.csv").unlink()
    (out / "runs.csv").symlink_to(f / "report.html")
    assert main([*args, "--refresh"]) == 2 and "my-secret" in (f / "report.html").read_text()


def test_history_only_export_is_anonymous_and_keeps_invalid_trace(tmp_path):
    rows = [sample("Private A", [1, 2]), sample("Private B", [3, 4])]
    rows[0]["reviews"][0]["receipt"]["status"] = "invalid"
    save(tmp_path / "results.json", rows)
    dest = tmp_path / "out"
    assert (
        main(["summarize", "--history", str(tmp_path / "results.json"), "--output", str(dest)]) == 0
    )
    data = json.loads((dest / "summary.json").read_text())["history"][0]
    assert data["axes"]["style"]["means"] == [2, 4]
    assert data["rounds"][0]["excluded"] and data["rounds"][0]["row"] == 1
    assert "Private" not in (dest / "index.html").read_text()
    assert data["trace"]["file"] == str(tmp_path / "results.json")
    assert str(tmp_path) not in (dest / "index.html").read_text()


def test_browser_offline_filter_pair_and_untrusted_html(tmp_path):
    root = tmp_path / "raw"
    out = tmp_path / "out"
    run(root)
    run(root, "b", route="second", inputs=dict(video="only"), usage=usage(200))
    run(root, "c", route="second", inputs=dict(video="only"), status="failed", case="missing")
    guide = tmp_path / "guide.json"
    danger = "</script><script>window.attack=1</script>"
    (root / "audit/test").mkdir(parents=True)
    (root / "audit/test/notes.txt").write_text("合成")
    control = dict(title="空对照", axis="对照", expected="x", rounds=[])
    save(
        guide,
        dict(title=danger, audit=dict(test=dict(controls=[control])),
             routes={"text": "转写", "second": "直看"}, cases={"sample": danger}),
    )
    assert main(["summarize", str(root), "--guide", str(guide), "--output", str(out)]) == 0
    assert danger not in (out / "index.html").read_text()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        errors = []
        for width in (390, 1440):
            page = browser.new_page(viewport=dict(width=width, height=850), offline=True)
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.on(
                "request",
                lambda req: errors.append(req.url) if not req.url.startswith("file:") else None,
            )
            page.goto((out / "index.html").as_uri())
            assert page.locator("h1").inner_text() == danger
            assert not page.evaluate("window.attack")
            assert "未复判" in page.locator("#controls").text_content()
            assert "符合" not in page.locator("#controls").text_content()
            assert "+100" in page.locator("#paired").inner_text()
            page.select_option("#left", "S02")
            page.select_option("#right", "S01")
            assert "-100" in page.locator("#paired").inner_text()
            page.locator("#all").click()
            page.locator("#shared").click()
            page.locator('[data-scheme="S01"]').click()
            page.locator('[data-open="R001"]').click()
            assert "六维评审未导入" in page.locator(".detail").inner_text()
            page.select_option("#pickState", "failed")
            assert page.locator("#runs .empty").count() == 1
            page.locator("#reset").click()
            assert page.locator("#runs tbody tr").count() == 3
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert not errors
            page.close()
        browser.close()


@pytest.mark.parametrize("field", ["model", "stop_reason"])
def test_unidentified_or_unfinished_judge_is_not_a_comparable_pair(field):
    row = sample("a", [1, 3])
    for r in row["reviews"]:
        del r["receipt"][field]
    assert reliability([row])["axes"]["style"]["pairs"] == 0


def test_broken_prior_attempt_cannot_report_partial_usage(tmp_path):
    root = tmp_path.resolve()
    run(root, attempt=2)
    path = log(root, "a-0.jsonl", [turn()])
    with path.open("a") as stream:
        stream.write("{")
    log(root, "a-1.jsonl", [turn()])
    row, = analyze(root, {}, [])["rows"]
    assert row["metrics"]["total"] is None
    assert row["attempts"][-1]["tokens"]["total"] == 115


@pytest.mark.parametrize("html", ["<title>失败</title>", "error", "<h1>空壳</h1><p></p>"])
def test_non_article_is_not_eligible(tmp_path, html):
    root = tmp_path.resolve()
    (run(root) / "report.html").write_text(html)
    row, = analyze(root, {}, [])["rows"]
    assert not row["eligible"]


def test_guide_does_not_overlap_export_and_requires_valid_sections(tmp_path):
    root = tmp_path / "source"
    run(root)
    dest = tmp_path / "snapshot"
    args = ["summarize", str(root), "--output", str(dest)]
    assert main(args) == 0
    nested = dest / "index.html"
    save(nested, {"title": "保留"})
    assert main([*args, "--guide", str(nested), "--refresh"]) == 2
    assert json.loads(nested.read_text()) == {"title": "保留"}
    guide = tmp_path / "guide.json"
    for invalid in (dict(focus=None), dict(history=[])):
        save(guide, invalid)
        assert main([*args, "--guide", str(guide), "--refresh"]) == 2


@pytest.mark.parametrize("template", ["brief-report-template.html", "report-template.html"])
@pytest.mark.parametrize("body,ok", [("", False), ("<p hidden>隐藏</p>", False),
                                      ("<p>有效正文</p>", True)])
def test_header_and_hidden_prose_are_not_an_article(tmp_path, template, body, ok):
    import re

    from video_report_agent.pi import SKILL

    root = tmp_path.resolve()
    html = (SKILL / "assets" / template).read_text()
    html = html.replace("{{BODY}}", body).replace("{{VIDEO_DESCRIPTION}}", "")
    (run(root) / "report.html").write_text(re.sub(r"\{\{\w+\}\}", "标题", html))
    row, = analyze(root, {}, [])["rows"]
    assert row["eligible"] is ok
