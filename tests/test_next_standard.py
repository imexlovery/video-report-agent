"""Synthetic Standard cases cover layout, review, provenance and export boundaries."""

import json

import pytest
from playwright.sync_api import sync_playwright
from test_next_agent import DRAFT, TEXT, U, V, act, session

from video_report_agent.next_report.evidence import Evidence
from video_report_agent.next_report.render import Article, render
from video_report_agent.next_report.standard import render_standard
from video_report_agent.report_runtime import bridge, config, providers

T = """# 合成示例
Bilibili；测试；《示例》；https://www.bilibili.com/video/BV1qxn16yEvP/?p=2&t=4

[unit-000001 | 1.000–8.000s] 原声一 <script>藏在转写里</script>
[unit-000002 | 17.120–25.220s] 原声二
[unit-000003 | 63.030–101.005s] 不同意见的依据
"""
HEAD = '<h1>例子 &amp; 条件</h1><p data-source-units="unit-000001">导语。</p>'
START = HEAD + "<h2>小标题</h2>"


def group(kind, n, value="这是说明", uid=V):
    items = "".join(
        f'<div data-source-units="{uid}"><dt>项目{i}</dt><dd>{value}</dd></div>' for i in range(n)
    )
    return f'<dl class="{kind}">{items}</dl>'


def parse(draft):
    return Article(draft, Evidence(T), imported=False, standard=True)


def test_editor_is_preloaded_and_not_the_full_template(tmp_path):
    s, calls = session(tmp_path, [HEAD])
    s.run(T)
    prompt = calls[0][0]
    assert prompt.count(T) == 1 and "viewpoints" in prompt and "definitions" in prompt
    assert "<style>" not in prompt
    assert "只输出语义 HTML 正文片段" not in prompt
    page = (s.output / "report.html").read_text()
    assert 'class="paper"' in page and "{{BODY}}" not in page and "{{TITLE}}" not in page


def test_brief_keeps_its_previous_reader(tmp_path):
    s, calls = session(tmp_path, [HEAD], brief=True)
    s.run(T)
    assert "viewpoints" not in calls[0][0] and "本次为速览" in calls[0][0]
    assert 'class="paper"' not in (s.output / "report.html").read_text()


def test_review_identifies_unreferenced_range_and_submit_is_optional(tmp_path):
    s, calls = session(tmp_path, [act("review", HEAD), act("submit")])
    s.run(T)
    assert "unit-000002–unit-000003" in calls[1][0]
    assert "不同意见的依据" in calls[1][0]
    assert (s.output / "draft.txt").read_text() == HEAD


def test_rejected_first_draft_can_be_corrected_by_line(tmp_path):
    s, calls = session(
        tmp_path,
        [
            DRAFT.replace(U, "unit-999999"),
            act("edit", f'<p data-source-units="{U}">修订。</p>', start=2, end=2, submit=True),
        ],
    )
    s.run(TEXT)
    assert "被拒的初稿" in calls[1][0] and "2 <p " in calls[1][0]
    assert "修订。" in (s.output / "report.html").read_text()
    assert not (s.output / "draft-1.txt").exists()


@pytest.mark.parametrize("count", [1, 2, 5, 9, 15])
def test_all_items_are_preserved_with_bindings(count):
    a = parse(START + group("definitions", count))
    first = render(a, origin="精读")
    assert first == render(a, origin="精读")
    assert first.count("<dt>项目") == count
    assert first.count(f'data-source-units="{V}"') == count
    assert f"项目{count - 1}</dt>" in first


@pytest.mark.parametrize(
    "malformed",
    [
        '<dl class="definitions"><div><dt>空</dt></div></dl>',
        '<dl class="viewpoints"><div><dt>人</dt><dd> </dd></div></dl>',
        '<dl class="metrics"><div>遗落文本<dt>金额</dt><dd>30</dd></div></dl>',
        "<div><h2>嵌套标题</h2></div>",
    ],
)
def test_invalid_shape_returns_actionable_error(malformed):
    with pytest.raises(ValueError, match="dl|h2"):
        parse(START + malformed)


def test_theme_and_template_cannot_be_overridden_by_content():
    a = parse(
        START + '<p onclick="fail()" style="position:fixed" class="callout report-nav evil">'
        "&lt;img src=x onerror=fail()&gt;</p>" + group("percent", 2, "未知")
    )
    html = render(a, origin="精读")
    assert 'class="callout"' in html and 'onclick="fail()"' not in html
    assert "evil" not in html and "<img src=x" not in html and "<meter " not in html
    assert '<dl class="definitions">' in html and "未知" in html
    assert "<script>藏在转写里" not in html
    assert "藏在转写里" not in render_standard(a, public=True)


def test_real_browser_theme_sources_times_and_reflow():
    draft = (
        START
        + group("definitions", 6)
        + group("viewpoints", 2)
        + group("evidence", 3)
        + "<h2>后续</h2>"
        + group("comparison", 2, uid="unit-000003")
        + group("metrics", 3, "105 米")
        + group("percent", 3, "75.5%")
        + '<ol class="steps"><li>开始</li></ol>'
        + '<ul class="branches"><li>方案</li></ul><p class="keyline">条件</p>'
    )
    article = parse(draft)
    page_html = render_standard(article)
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        for width in (1440, 390):
            p = browser.new_page(
                viewport={"width": width, "height": 900}, offline=True, is_mobile=width == 390
            )
            p.set_default_timeout(2500)
            errors = []
            p.on("pageerror", lambda e: errors.append(str(e)))
            p.set_content(page_html)
            assert p.locator("nav a").count() == 2
            assert p.locator("section .section-time a").last.inner_text() == "00:17–01:42"
            assert p.locator(".section-time a").first.get_attribute("href").endswith("?p=2&t=17")
            assert p.locator(".definitions dd .cite").count() == 6
            assert p.locator(".viewpoints dd").count() == 2
            assert p.locator(".comparison h3").count() == 2
            assert p.locator(".evidence-body").count() == 3
            assert p.locator(".stats .value").count() == 3
            assert (
                p.locator(".branches>ul>li").evaluate(
                    "el => getComputedStyle(el,'::before').borderTopWidth"
                )
                == "1px"
            )
            assert p.locator('meter[value="75.5"]').count() == 3
            p.locator(".evidence-body .cite").first.click()
            assert "原声二" in p.locator("dialog").inner_text()
            p.keyboard.press("Escape")
            p.locator(".report-theme-toggle").click()
            assert p.locator("html").get_attribute("data-report-theme") == "dark"
            assert p.evaluate("document.documentElement.scrollWidth<=innerWidth+1")
            assert not errors
            p.close()


def test_hosted_export_has_only_article_and_safe_metadata(monkeypatch, tmp_path):
    def generate(*args):
        return dict(
            model=config.ASTRA,
            status="completed",
            text=START + group("evidence", 5),
            usage=None,
            subscription=True,
        )

    monkeypatch.setattr(config, "login", lambda: "test")
    monkeypatch.setattr(providers, "codex", generate)
    metadata = dict(
        model_selection=config.selection(config.ASTRA, "low", provider=config.CODEX),
        next_runtime=dict(strategy="agent", public=True, terms=False, verify=False, max_calls=3),
        description="<脚本>",
        report_mode="standard",
    )
    (tmp_path / "input.json").write_text(json.dumps(metadata))
    (tmp_path / "transcript.md").write_text(T)
    bridge.generate_report(tmp_path, metadata)
    html = (tmp_path / "report.html").read_text()
    assert html.count("evidence-body" + '"') == 5
    assert html.index("</header>") < html.index("&lt;脚本&gt;") < html.index("<section id=")
    for marker in (
        "原声一",
        "不同意见的依据",
        "<dialog ",
        'id="sources"',
        "<script",
        'class="open"',
    ):
        assert marker not in html


def test_repair_has_no_second_call_for_zero_width_emphasis(tmp_path):
    draft = HEAD.replace("导语。", "<\u200b\u200bstrong>导\u200b语</strong>。")
    s, calls = session(tmp_path, [draft])
    s.run(T, repair=True)
    assert len(calls) == 1
    assert "<strong>导\u200b语</strong>" in (s.output / "draft.txt").read_text()


def test_does_not_turn_unknown_markup_into_elements():
    from video_report_agent.report_runtime.normalize import normalize

    raw = "<\u200bscript>内容<\u200b/strong data-x='bad'>"
    assert normalize(raw, Evidence(T)) == raw


def test_responses_allows_complete_standard_without_changing_brief(tmp_path):
    limits = []

    def answer(model, effort, prompt, parts, limit):
        limits.append(limit)
        return dict(model=model, text=HEAD, status="completed", usage=None)

    for i, brief in enumerate((True, False)):
        s, _ = session(tmp_path / str(i), [], brief=brief)
        s.backend = answer
        s.run(T)
    assert limits == [6000, 16000]


def test_long_report_time_ranges_and_links():
    transcript = T.replace(
        "www.bilibili.com/video/BV1qxn16yEvP/?p=2&t=4", "youtu.be/example?list=ABC&t=4&start=12"
    )
    transcript += "[unit-000004 | 3700.020–3700.860s] 结尾"
    a = Article(
        START
        + group("definitions", 2)
        + '<h2>终章</h2><p data-source-units="unit-000004">末段</p>',
        Evidence(transcript),
        imported=False,
        standard=True,
    )
    page = render_standard(a)
    assert "00:00:17–00:00:26" in page and "01:01:40–01:01:41" in page
    assert "https://youtu.be/example?list=ABC&amp;t=3700s" in page


@pytest.mark.parametrize("public", [True, False])
def test_standard_reimport_excludes_controls_but_retains_data(public):
    a = parse(START + group("percent", 2, "20%") + "<ol reversed><li>末项</li></ol>")
    result = render_standard(a, public=public)
    restored = Article(result, a.source, imported=True)
    assert "对照原文" not in restored.html
    assert "末项" in restored.html and restored.html.count("20%") == 2
    assert restored.references == a.references


def test_rejected_draft_can_be_fixed_across_two_turns(tmp_path):
    draft = DRAFT.replace(U, "unit-111") + '\n<p data-source-units="unit-222">第二段</p>'
    s, calls = session(
        tmp_path,
        [
            draft,
            act("edit", f'<p data-source-units="{U}">第一段</p>', start=2, end=2, submit=True),
            act("edit", f'<p data-source-units="{V}">第二段</p>', start=3, end=3, submit=True),
        ],
    )
    s.run(TEXT)
    assert "第一段" in calls[-1][0]
    assert "第一段" in (s.output / "draft.txt").read_text()


def test_long_category_reflow_never_drops_items():
    r = render_standard(
        parse(START + group("definitions", 9, "这是一段有较多具体内容的分类说明。" * 12))
    )
    assert "categories-detailed" in r and r.count('class="category"') == 9
    assert r.count(f'data-source-units="{V}"') == 9


def test_ambiguous_percent_and_deep_structure():
    html = render_standard(parse(START + group("percent", 2, "2<br>5%")))
    assert "<meter" not in html and "2<br>5%" in html
    with pytest.raises(ValueError, match="嵌套过深"):
        parse(START + "<div>" * 1050 + "内容" + "</div>" * 1050)
