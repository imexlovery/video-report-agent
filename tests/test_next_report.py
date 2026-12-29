"""Fixed synthetic inputs exercise delivery and provenance, never model quality."""

import json
import sys

import pytest
from playwright.sync_api import sync_playwright

from video_report_agent import cli
from video_report_agent.next_report import run_next
from video_report_agent.next_report.evidence import Evidence
from video_report_agent.next_report.render import Article, render
from video_report_agent.report_eval.__main__ import main as evaluate
from video_report_agent.report_eval.browser import inspect
from video_report_agent.report_eval.browser import render as render_evaluation
from video_report_agent.report_eval.judge import Finding, material, request, validate

TRANSCRIPT = """# 看表
示例; 小夏; 看表; https://example.invalid/video

文字稿主来源：asr

[unit-000001 | 1.230–3.000s] 甲说刻度可能是七。
[unit-000002 | 3.000–5.000s] 乙转述老师的提醒。
"""
OBS = dict(id="av-1", unit_id="unit-000001", quote="可能是七", start_ms=1500, end_ms=2200,
           channel="screen", status="uncertain", text="指针靠近刻度六。",
           conflicts_with="unit-000001")
DRAFT = ('<h1>读数</h1><p data-source-units="unit-000001 av-1">甲说可能是七。</p>'
         '<h2>提醒</h2><p data-source-units="unit-000002">乙转述了提醒。</p>')


@pytest.fixture
def materials(tmp_path):
    transcript = tmp_path / "transcript.md"
    transcript.write_text(TRANSCRIPT)
    evidence = tmp_path / "local.json"
    evidence.write_text(json.dumps([OBS]))
    return transcript, evidence


def test_export_and_import_run_offline_without_configuration(materials, tmp_path, monkeypatch):
    transcript, evidence = materials
    monkeypatch.setattr(cli, "load_dotenv", lambda *_: pytest.fail("read dotenv"))
    monkeypatch.setattr("video_report_agent.pi.PiRunner", lambda: pytest.fail("used Pi"))
    (tmp_path / "notes.txt").write_text("do not load other files")
    target = tmp_path / "prep"
    command = ["video-report", "next", str(transcript), "--evidence", str(evidence), "--output"]
    monkeypatch.setattr(sys, "argv", [*command, str(target), "--prepare"])
    assert cli.main() == 0
    prompt = (target / "prompt.txt").read_text()
    assert "do not load" not in prompt and "template.html" not in prompt
    assert prompt.index("甲说刻度") < prompt.index("指针靠近") < prompt.index("乙转述")
    assert "画面·存疑，与 unit-000001 冲突" in prompt
    assert "1.500–2.200s" in prompt and prompt.count("指针靠近") == 1
    assert (target / "transcript.md").read_bytes() == transcript.read_bytes()
    assert not (target / "report.html").exists()
    fragment = tmp_path / "existing.html"
    fragment.write_text("<h1>题目</h1><p>原文片段。</p>")
    out = tmp_path / "import"
    monkeypatch.setattr(sys, "argv", [*command, str(out), "--import-html", str(fragment)])
    assert cli.main() == 0
    result = json.loads((out / "result.json").read_text())
    assert result["mode"] == "import" and result["bindings"] == 0
    assert (out / "draft.txt").read_text() == fragment.read_text()
    assert not (out / "prompt.txt").exists()
    assert not (out / "pi.events.jsonl").exists()
    assert cli.main() == 1  # no implicit overwrite
    assert transcript.read_text() == TRANSCRIPT


def test_next_reader_is_not_standard_or_article_text_in_evaluation(materials, tmp_path):
    transcript, evidence = materials
    draft = tmp_path / "article.html"
    draft.write_text(DRAFT.replace(" av-1", ""))
    run = tmp_path / "reader"
    run_next(transcript, run, evidence=evidence, import_html=draft)
    out = tmp_path / "evaluation"
    assert evaluate(["--run", str(run), "--output", str(out)]) == 1  # Browser only
    row, = json.loads((out / "results.json").read_text())
    assert not row["errors"] and row["scope"] == "browser"
    assert row["mode"] == "next" and row["title"] == "读数"
    request = json.loads((out / row["folder"] / "request.json").read_text())
    assert [b["text"] for b in request["blocks"].values()] == [
        "读数", "甲说可能是七。", "提醒", "乙转述了提醒。",
    ]
    assert "av-1" not in request["actual"]  # Observation added only during import.
    assert material(transcript.parent)["mode"] == "standard"


@pytest.mark.parametrize("patch", [
    {"quote": "不存在"}, {"quote": ""}, {"start_ms": 3000, "end_ms": 4000},
    {"start_ms": 2200}, {"status": "correct"}, {"id": "unit-000001"},
    {"unit_id": "unit-000003"}, {"conflicts_with": "av-missing"}, {"conflicts_with": "av-1"},
    {"text": "一行\n另一行"}, {"evaluation": "never send this"},
])
def test_reject_wrong_evidence(patch):
    with pytest.raises(ValueError):
        Evidence(TRANSCRIPT, json.dumps([{**OBS, **patch}]))


@pytest.mark.parametrize("bad", [
    "", TRANSCRIPT + "漏了一行", TRANSCRIPT + TRANSCRIPT.splitlines()[-1],
    TRANSCRIPT.replace("1.230", "3.500"), "无时间的文字",
])
def test_require_complete_canonical_input(bad):
    with pytest.raises(ValueError):
        Evidence(bad)


def test_conflicting_sources_stay_separate():
    second = {**OBS, "id": "av-2", "status": "observed", "channel": "audio",
              "conflicts_with": "av-1", "text": "口述为七。"}
    source = Evidence(TRANSCRIPT, json.dumps([OBS, second]))
    assert "与 av-1 冲突" in source.prompt()
    assert [r["id"] for r in source.records()] == ["unit-000001", "av-1", "av-2", "unit-000002"]
    assert Evidence(TRANSCRIPT).prompt().endswith(TRANSCRIPT)
    with pytest.raises(ValueError, match="重复"):
        Evidence(TRANSCRIPT, json.dumps([OBS, OBS]))


@pytest.mark.parametrize("fragment", [
    "<h1>标题</h1>", "<h1>题</h1><p>没有来源</p>", "<p>没有标题</p>",
    DRAFT.replace("av-1", "av-2"), DRAFT.replace("unit-000002", "unit-3"),
    DRAFT + "<script>fetch('x')</script>", DRAFT + "<p>缺结尾", DRAFT + "<h1>两个</h1>",
    DRAFT + "<p> </p>", DRAFT + '<p data-source-frames="xx">帧</p>',
    DRAFT + "<li>残缺的列表</li>", DRAFT + "附加说明",
])
def test_reject_bad_generation(fragment):
    with pytest.raises(ValueError):
        Article(fragment, Evidence(TRANSCRIPT, json.dumps([OBS])), imported=False)


def test_legacy_import_preserves_text_and_rebuilds_markup():
    hostile = '</script><img src=x onerror=bad()>'
    source = Evidence(TRANSCRIPT.replace("可能是七", hostile))
    old = """<!doctype html><html><head><style>private</style></head><body>
    <main class="paper"><header><h1>标题</h1><p class="meta">旧来源</p></header>
    <nav>过时的目录</nav><section><h2><span class="num">1</span>题
    <span class="section-time"><a href="#">过时的时间</a></span></h2>
    <div data-source-units="unit-000002"><p onclick="bad()" style="display:none">原句
    <strong>原有加粗</strong></p></div><pre><code>x &lt; 2</code></pre></section>
    <footer>旧页脚</footer></main></body></html>"""
    mismatched = old.replace("旧来源", '<a href="https://example.invalid/other">另一来源</a>')
    with pytest.raises(ValueError, match="链接不一致"):
        Article(mismatched, source, imported=True)
    article = Article(old, source, imported=True)
    assert article.bindings == 1 and "原句" in article.html
    assert "<strong>原有加粗</strong>" in article.html
    assert "<code>x &lt; 2</code>" in article.html
    assert "过时" not in article.html and "旧" not in article.html
    assert "onclick" not in article.html and "style=" not in article.html
    html = render(article, origin="导入重排")
    assert hostile not in html and "private" not in html
    assert r"\u003c/script>" not in html and 'id="sources"' not in html


@pytest.mark.parametrize("finish", ["stop", "error", "end_only", "empty"])
def test_next_cli_pi_rpc(materials, tmp_path, monkeypatch, finish):
    transcript, evidence = materials
    executable = tmp_path / "fake-pi"
    executable.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
request = json.loads(sys.stdin.readline())
assert request["message"] == Path("prompt.txt").read_text()
assert "--no-tools" in sys.argv and "--no-skills" in sys.argv
assert not Path("SKILL.md").exists() and not Path("assets").exists()
def end(reason, text):
    print(json.dumps(dict(type="message_end", message=dict(role="assistant", stopReason=reason,
        content=[dict(type="thinking",thinking="hidden"),dict(type="text",text=text)]))))
end("stop","discard earlier text")
print(json.dumps(dict(type="agent_end")))
end({"'error'" if finish=="error" else "'stop'"}, {repr('' if finish=='empty' else DRAFT)})
print(json.dumps(dict(type="agent_end")))
if {finish!r} != 'end_only': print(json.dumps(dict(type="agent_settled")))
""")
    executable.chmod(0o755)
    monkeypatch.setattr("video_report_agent.pi.PI_AGENT_DIR", tmp_path / "config")
    monkeypatch.setattr("video_report_agent.pi.shutil.which", lambda _: str(executable))
    monkeypatch.setattr(cli, "load_dotenv", lambda *_: None)
    monkeypatch.setenv("PI_TASK_ISOLATION", "local")
    monkeypatch.setenv("PI_API_KEY", "fixture-only")
    out = tmp_path / "new"
    monkeypatch.setattr(sys, "argv", ["video-report", "next", str(transcript),
                        "--evidence", str(evidence), "--output", str(out), "--generate"])
    assert cli.main() == (0 if finish == "stop" else 1)
    assert "fixture-only" not in (out / "invocation.json").read_text()
    trace = [json.loads(line) for line in (out / "run.trace.jsonl").read_text().splitlines()]
    if finish != "stop":
        assert not (out / "report.html").exists()
        assert trace[-1]["status"] == "error"
        return
    assert [r["stage"] for r in trace if r["type"] == "stage_end"] == [
        "evidence", "agent", "render"]
    assert (out / "draft.txt").read_text() == DRAFT
    html = (out / "report.html").read_text()
    assert 'data-source-units="unit-000001" data-source-evidence="av-1"' in html
    assert "discard earlier" not in html and "hidden" not in (out / "pi.events.jsonl").read_text()
    assert json.loads((out / "result.json").read_text())["bindings"] == 2
    source = material(out)
    assert source["mode"] == "next"
    assert source["actual"]["av-1"] == OBS["text"]
    assert source["observations"]["av-1"]["status"] == "uncertain"
    (out / "observations.json").write_text(json.dumps([{**OBS, "text": "改过的记录"}]))
    with pytest.raises(ValueError, match="写作输入"):
        material(out)
    (out / "observations.json").write_text("[]")
    with pytest.raises(ValueError, match="数量"):
        material(out)


def test_next_av_citations_use_observation_text_and_keep_both_bindings(
    materials, tmp_path, monkeypatch,
):
    async def write(self, workspace, prompt):
        return DRAFT.replace('units="unit-000002"', 'units="av-1"')

    monkeypatch.setattr("video_report_agent.pi.PiRunner.write_article", write)
    out = tmp_path / "next"
    run_next(materials[0], out, evidence=materials[1], generate=True)
    source = material(out)
    data = render_evaluation(out / "report.html", tmp_path)
    req = request(data, source, {}, ({}, {}))
    assert req["blocks"]["b2"]["source_units"] == "unit-000001"
    assert req["blocks"]["b2"]["source_evidence"] == "av-1"
    assert req["blocks"]["b4"]["source_evidence"] == "av-1"
    assert "source_units" not in req["blocks"]["b4"]
    assert req["observations"]["av-1"]["conflicts_with"] == "unit-000001"
    finding = Finding(
        check="fidelity.logic", status="review", severity="none", reason="核对冲突",
        block="b2", quote="甲说", shot="", input_status="unknown",
        source=[dict(id="av-1", quote="指针靠近刻度六")],
    )
    validate(finding, req, {})
    finding.source[0].quote = "可能是七"
    with pytest.raises(ValueError, match="来源逐字引文"):
        validate(finding, req, {})
    assert all(r["status"] == "pass" for r in inspect(data, source["actual"], "next"))
    data["views"]["desktop"]["evidence_refs"][0]["ids"] = "av-missing"
    assert any(
        r["check"] == "binding.evidence_refs" and r["status"] == "fail"
        for r in inspect(data, source["actual"], "next")
    )


def test_next_does_not_downgrade_docker(materials, tmp_path, monkeypatch):
    monkeypatch.setenv("PI_TASK_ISOLATION", "docker")
    from video_report_agent.pi import PiError
    with pytest.raises(PiError, match="Local"):
        run_next(materials[0], tmp_path / "run", generate=True)


def test_reader_offline(materials, tmp_path):
    transcript, evidence = materials
    draft = tmp_path / "draft.html"
    draft.write_text(DRAFT)
    output = tmp_path / "run"
    run_next(transcript, output, evidence=evidence, import_html=draft)
    errors = []
    with sync_playwright() as p, p.chromium.launch() as browser:
        for width in (390, 1440):
            page = browser.new_page(viewport={"width": width, "height": 800}, offline=True)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto((output / "report.html").as_uri())
            assert page.evaluate("document.documentElement.scrollWidth") == width
            assert page.locator(".cite,.open,dialog,#sources,#query").count() == 0
            assert "指针靠近刻度六" not in page.content()
            assert "乙转述老师的提醒" not in page.content()
            assert page.locator("[data-source-evidence]").count() == 1
            if width == 390:
                page.locator("#menu").click()
            page.locator("nav a").click()
            assert page.url.endswith("#chapter-1")
            page.close()
    assert not errors


def test_table_overflow_hint_tracks_viewport_without_resize_loop():
    cells = "<td>数据</td>" * 5
    draft = DRAFT + f'<table><tr data-source-units="unit-000002">{cells}</tr></table>'
    source = Evidence(TRANSCRIPT, json.dumps([OBS]))
    html = render(Article(draft, source, imported=False), origin="导入重排")
    errors = []
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 390, "height": 800}, offline=True)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_content(html)
        page.wait_for_selector(".scroll.wide.more")
        page.set_viewport_size({"width": 1440, "height": 800})
        page.wait_for_selector(".scroll:not(.wide):not(.more)")
        page.set_viewport_size({"width": 390, "height": 800})
        page.wait_for_selector(".scroll.wide.more")
        assert page.locator("tr .cite").count() == 0
    assert not errors


def test_standard_text_link_must_match_even_with_shared_ids():
    draft = """<!doctype html><html><main><header><h1>题目</h1>
    <p class="meta">示例；作者；《看表》；https://example.invalid/other</p></header>
    <p data-source-units="unit-000001">甲的读数</p></main></html>"""
    with pytest.raises(ValueError, match="链接不一致"):
        Article(draft, Evidence(TRANSCRIPT), imported=True)
    aligned = draft.replace("/other", "/video/")
    assert Article(aligned, Evidence(TRANSCRIPT), imported=True).bindings == 1


def test_standard_table_groups_and_numbering_keep_their_meaning():
    draft = """<!doctype html><html><main><h1>题</h1><p>按组读表。</p>
    <article data-source-units="unit-000001"><h3>甲组</h3></article>
    <h3 data-source-units="unit-000002">乙组</h3>
    <table><colgroup><col style="width:10%"/><col span="2"></colgroup>
    <thead><tr><th>组</th><th>时间</th><th>值</th></tr></thead>
    <tbody><tr><th scope="rowgroup" colspan="3">第一天</th></tr>
    <tr><td rowspan="2">甲</td><td>上午</td><td>30</td></tr>
    <tr><td>下午</td><td>40</td></tr></tbody></table>
    <ol start="3"><li>测量</li><li value="7">复核</li></ol></main></html>"""
    source = Evidence(TRANSCRIPT)
    article = Article(draft, source, imported=True)
    assert article.bindings == 2
    assert '<colgroup><col><col span="2"></colgroup>' in article.html
    assert '<th scope="rowgroup" colspan="3">' in article.html
    assert '<td rowspan="2">甲' in article.html
    assert '<ol start="3"><li>测量</li><li value="7">' in article.html
    with pytest.raises(ValueError, match="colspan"):
        Article(draft.replace('colspan="3"', 'colspan="3&amp;x"'), source, imported=True)


def test_short_last_section_highlights_at_scroll_end():
    source = Evidence(TRANSCRIPT, json.dumps([OBS]))
    draft = DRAFT + '<h2>末节</h2><p data-source-units="unit-000002">结束。</p>'
    html = render(Article(draft, source, imported=False), origin="导入重排")
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 860}, offline=True)
        page.set_content(html)
        page.add_style_tag(content="main h2:first-of-type{padding-bottom:1100px}")
        page.evaluate("scrollTo({top:document.body.scrollHeight,behavior:'instant'})")
        page.wait_for_function("scrollY > 0")
        page.evaluate("window.dispatchEvent(new Event('scroll'))")
        assert page.locator("nav a").last.get_attribute("aria-current") == "location"
        page.evaluate("scrollTo({top:0,behavior:'instant'})")
        page.evaluate("window.dispatchEvent(new Event('scroll'))")
        assert page.locator("nav a").last.get_attribute("aria-current") is None
