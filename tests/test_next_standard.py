"""Synthetic Standard cases cover layout, review, provenance and export boundaries."""

import json

import pytest
from next_fixtures import ASTRA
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


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.2-sol", ASTRA])
def test_editor_is_preloaded_and_not_the_full_template(tmp_path, model):
    s, calls = session(tmp_path, [HEAD], model=model)
    s.run(T)
    prompt = calls[0][0]
    assert prompt.count("单人自述保持第一人称视角") == 1
    assert prompt.count(T) == 1 and "viewpoints" in prompt and "definitions" in prompt
    assert '<dl class="pairs">' in prompt and '<strong class="diff">' in prompt
    assert "<style>" not in prompt
    assert "只输出语义 HTML 正文片段" not in prompt
    page = (s.output / "report.html").read_text()
    assert 'class="masthead"' not in page and "轻量图文精读" not in prompt
    assert 'class="paper"' in page and "{{BODY}}" not in page and "{{TITLE}}" not in page


def test_review_accepts_math_variables_without_live_attributes(tmp_path):
    draft = HEAD + f'<p data-source-units="{U}">第 <var onclick="bad()">n</var> 次。</p>'
    s, _ = session(tmp_path, [act("review", draft), act("submit")])
    s.run(T)
    assert s.stages[0]["status"] == "ok"
    html = (s.output / "report.html").read_text()
    assert "<var>n</var>" in html and 'onclick="bad()"' not in html
    with pytest.raises(ValueError, match="嵌套"):
        parse(HEAD + "<var><p>错误嵌套</p></var>")


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.2-sol", ASTRA])
def test_brief_keeps_its_previous_reader(tmp_path, model):
    s, calls = session(tmp_path, [HEAD], brief=True, model=model)
    s.run(T)
    assert calls[0][0].count("单人自述保持第一人称视角") == 1
    assert "viewpoints" not in calls[0][0] and "本次为速览" in calls[0][0]
    assert 'class="pairs"' not in calls[0][0] and 'class="diff"' not in calls[0][0]
    assert 'class="paper"' not in (s.output / "report.html").read_text()


def test_review_identifies_unreferenced_range_and_submit_is_optional(tmp_path):
    s, calls = session(tmp_path, [act("review", HEAD), act("submit")])
    s.run(T)
    assert "unit-000002–unit-000003" in calls[1][0]
    assert "不同意见的依据" in calls[1][0]
    assert (s.output / "draft.txt").read_text() == HEAD


def test_standard_reviews_the_end_and_local_density_without_shortening(tmp_path):
    source = "".join(f"[unit-{i:06} | {i}.000–{i + 1}.000s] 观点{i}\n" for i in range(1, 41))
    draft = (
        HEAD
        + "".join(f'<p data-source-units="unit-{i:06}">正文{i}。</p>' for i in range(2, 30))
        + group("comparison", 1, "窄列说明" * 28, uid="unit-000040")
    )
    s, calls = session(tmp_path, [act("review", draft, visual="保留对照"), act("submit")])
    s.run("# 样例\n\n" + source)
    assert "不连续堆积三段" in calls[0][0] and "不因片长例行重写" in calls[0][0]
    feedback = calls[1][0].split("处来源绑定。")[-1]
    assert "第30处 unit-000040 观点40" in feedback and "unit-000039 观点39" in feedback
    assert "窄列说明" in feedback and "不删信息" in feedback
    assert "稿中尚无独立图" in feedback
    assert (s.output / "draft.txt").read_text() == draft
    assert "保留对照" not in (s.output / "report.html").read_text()


@pytest.mark.parametrize("settings", [{"budget": 2}, {"diagrams": False}])
def test_no_drawing_suggestion_when_unavailable(tmp_path, settings):
    s, calls = session(tmp_path, [act("review", HEAD), act("submit")], **settings)
    s.run(T)
    assert "稿中尚无独立图" not in calls[1][0]
    assert 'class="diagram"' not in calls[1][0]


@pytest.mark.parametrize("submit", [True, False])
def test_revise_disjoint_lines_together(tmp_path, submit):
    a = f'<p data-source-units="{U}">补充条件</p>'
    b = f'<p data-source-units="{V}">原来的例子</p>'
    draft = HEAD + "\n<h2>主题</h2>\n" + b + "\n<p>旧结论</p>"
    patch = f"@@ 2-2\r\n<h2>新主题</h2>\r\n{a}\r\n@@ 4-4\r\n<p>新结论</p>"
    answers = [act("review", draft), act("revise", patch, submit=submit)]
    if not submit:
        answers.append(act("submit"))
    s, calls = session(tmp_path, answers, budget=len(answers))
    s.run(T)
    assert '{"action":"revise"' not in calls[0][0] and '{"action":"revise"' in calls[1][0]
    assert (s.output / "draft-1.txt").read_text() == draft
    assert (s.output / "draft.txt").read_text() == "\n".join(
        [HEAD, "<h2>新主题</h2>", a, b, "<p>新结论</p>"]
    )
    assert s.stages[1]["submit"] is submit


@pytest.mark.parametrize(
    "last",
    [
        "@@ 1-1\n<p>重叠</p>",
        "@@ 3-3\n<p>越界</p>",
        "@@ 2 - 2\n<p>无效标记</p>",
        "@@ 2-2\n<script>禁止</script>",
        '@@ 2-2\n<p data-source-units="unit-999999">未知来源</p>',
        "@@ 2-2",
    ],
)
def test_invalid_revise_preserves_previous_snapshot(tmp_path, last):
    draft = HEAD + "\n<p>旧结论</p>"
    s, _ = session(
        tmp_path,
        [
            act("save", draft),
            act("revise", "@@ 1-1\n" + HEAD.replace("导语", "新导语") + "\n" + last),
            act("submit"),
        ],
    )
    s.run(T)
    assert s.stages[1]["status"] == "rejected"
    assert not (s.output / "draft-2.txt").exists()
    assert (s.output / "draft.txt").read_text() == draft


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


def test_revise_rejected_lines_in_place_and_keep_valid_middle(tmp_path):
    old = DRAFT.replace(U, "unit-999999")
    old += '\n<h2>中间标题</h2>\n<p data-source-units="unit-888888">依据</p>'
    more = f'<p data-source-units="{V}">可核对的条件</p>'
    patch = "@@ 2-2\n" + DRAFT.splitlines()[1] + "\n@@ 4-4\n" + more
    s, calls = session(tmp_path, [old, act("revise", patch, submit=True)])
    s.run(TEXT)
    assert "第 2 行" in calls[1][0] and '"action":"revise"' in calls[1][0]
    assert (s.output / "draft.txt").read_text() == DRAFT + "\n<h2>中间标题</h2>\n" + more


def test_table_cell_citations_keep_scope_and_verify_each_id(tmp_path):
    table = (
        '<table><tr data-source-units="1"><th scope="row" data-source-units="2">名称</th>'
        '<td data-source-units="3">条件</td></tr></table>'
    )
    s, _ = session(tmp_path, [HEAD + table])
    article = s.run(T, repair=True)
    assert article.references[-3:] == [[U], [V], ["unit-000003"]]
    assert 'scope="row"' in render_standard(article)
    with pytest.raises(ValueError, match="第 2 行.*unit-999999"):
        parse(HEAD + '\n<table><tr><td data-source-units="unit-999999">错</td></tr></table>')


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
        '<dl class="pairs"><div><dt>条件</dt><dd> </dd></div></dl>',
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
            assert p.locator(".definitions dd").count() == 6
            assert p.locator(".viewpoints dd").count() == 2
            assert p.locator(".comparison h3").count() == 2
            assert p.locator(".evidence-body").count() == 3
            assert p.locator(".stats .value").count() == 3
            positions = p.locator(".stats .value").evaluate_all(
                "nodes => nodes.map(e => e.getBoundingClientRect().y)"
            )
            assert len(set(positions)) == (3 if width == 390 else 1)
            assert (
                p.locator(".branches>ul>li").evaluate(
                    "el => getComputedStyle(el,'::before').borderTopWidth"
                )
                == "1px"
            )
            assert p.locator('meter[value="75.5"]').count() == 3
            assert p.locator("dialog,.cite,#sources,.open").count() == 0
            assert "原声二" not in page_html
            p.locator(".report-theme-toggle").click()
            assert p.locator("html").get_attribute("data-report-theme") == "dark"
            assert p.evaluate("document.documentElement.scrollWidth<=innerWidth+1")
            assert not errors
            p.close()


def test_hosted_export_has_only_article_and_safe_metadata(monkeypatch, tmp_path):
    def generate(*args):
        return dict(
            model=ASTRA,
            status="completed",
            text=START + group("evidence", 5),
            usage=None,
            subscription=True,
        )

    monkeypatch.setattr(config, "login", lambda: "test")
    monkeypatch.setattr(providers, "codex", generate)
    metadata = dict(
        model_selection=config.selection(ASTRA, "low", provider=config.CODEX),
        next_runtime=dict(
            route_ref=config.profile(config.CODEX, ASTRA).reference(),
            strategy="agent",
            public=True,
            terms=False,
            verify=False,
            max_calls=3,
        ),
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


def test_light_reader_keeps_unclassified_lists_and_plain_emphasis():
    source = Evidence(T)
    source.original_duration = 110
    draft = (
        START + '<dl class="pairs"><dt>状态</dt>'
        '<dd><strong class="diff">已完成</strong></dd></dl>'
    )
    article = Article(draft, source, imported=False, standard=True)
    assert "<dl><dt>状态</dt><dd><strong>已完成</strong></dd></dl>" in article.html


def test_local_comparisons_use_the_width_of_their_parent_and_preserve_sources():
    pairs = group("pairs", 3, "约 12 秒")
    draft = (
        START
        + f'<ul class="branches"><li data-source-units="{U}">试用记录{pairs}</li></ul>'
        + group("comparison", 2, "设置" + pairs, uid=U)
        + '<table><tr><th scope="row">范围</th>'
        + f'<td data-source-units="{V}"><strong class="diff other" style="display:none">'
        + "仅当前页</strong></td></tr></table>"
        + group("pairs", 5)
    )
    article = parse(draft)
    html = render_standard(article, public=True)
    assert '<strong class="diff">仅当前页</strong>' in html
    assert "<script" not in html and 'style="display:none"' not in html
    assert Article(html, article.source, imported=True).references == article.references
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(offline=True)
        page.set_content(html)
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 900})
            values = page.locator(".pairs dd").all_text_contents()
            assert values == ["约 12 秒"] * 9 + ["这是说明"] * 5
            assert page.locator(".pairs").evaluate_all(
                """groups => groups.map(dl => new Set(
                    [...dl.children].map(el => el.getBoundingClientRect().top)
                ).size)"""
            ) == [1 if width == 1440 else 3, 3, 3, 5]
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_percent_scale_is_independent_of_label_length():
    values = ["0%", "9.125%", "85%", "86.1%", "100％"]
    rows = "".join(
        f'<div data-source-units="{V}"><dt>版本{i}</dt><dd>{value}</dd></div>'
        for i, value in enumerate(values)
    )
    article = parse(START + f'<dl class="percent">{rows}</dl>')
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(offline=True)
        page.set_content(render_standard(article, public=True))
        assert page.locator(".percent dd").all_text_contents() == values
        for width in (920, 390):
            page.set_viewport_size({"width": width, "height": 900})
            tracks = page.locator(".percent meter").evaluate_all(
                """nodes => nodes.map(m => {
                    const {left, width} = m.getBoundingClientRect();
                    return [left, width, m.value, m.max];
                })"""
            )
            assert [v for _, _, v, _ in tracks] == [0, 9.125, 85, 86.1, 100]
            assert tracks[0][1] > 100
            assert all((x, w, limit) == (*tracks[0][:2], 100) for x, w, _, limit in tracks)


def test_ambiguous_percent_and_deep_structure():
    html = render_standard(parse(START + group("percent", 2, "2<br>5%")))
    assert "<meter" not in html and "2<br>5%" in html
    with pytest.raises(ValueError, match="嵌套过深"):
        parse(START + "<div>" * 1050 + "内容" + "</div>" * 1050)


def test_short_route_uses_standard_timeline_and_keeps_evidence():
    article = parse(
        START + f'<ol class="route"><li data-source-units="{U}"><strong>取样</strong> 观察</li>'
        f'<li data-source-units="{V}">对照</li></ol>'
    )
    for public in (True, False):
        html = render_standard(article, public=public)
        assert (
            '<ol class="steps steps-route">' in html and 'data-source-units="unit-000002"' in html
        )
        assert "对照原文" not in html


def test_compact_anchors_are_lossless_and_only_expand_with_repair(tmp_path):
    draft = (
        HEAD.replace(U, "1")
        + '<dl class="mapping"><div data-source-units="2 3"><dt>输入</dt><dd>输出</dd></div></dl>'
        + '<p class="keyline" data-source-units="003">结论</p>'
    )
    with pytest.raises(ValueError, match="找不到引用"):
        parse(draft)
    s, calls = session(tmp_path, [draft])
    article = s.run(T, repair=True)
    assert len(calls) == 1
    assert article.references == [[U], [V, "unit-000003"], ["unit-000003"]]
    assert 'data-source-units="unit-000002 unit-000003"' in (s.output / "draft.txt").read_text()


def test_compact_anchors_never_guess_source_ids():
    from video_report_agent.report_runtime.normalize import normalize

    source = Evidence(T + "[unit-01 | 102.000–104.000s] 歧义")
    mixed = normalize('<p data-source-units="2 99">示例</p>', source)
    assert 'data-source-units="unit-000002 99"' in mixed
    with pytest.raises(ValueError, match="找不到引用的来源 99"):
        parse(HEAD + mixed)
    for value in ("1", "2–3", "av-1"):
        raw = f'<p data-source-units="{value}">示例</p>'
        assert normalize(raw, source) == raw


def test_mobile_route_does_not_draw_lines_through_text():
    route = '<ol class="route"><li><strong>读取</strong>取出向量</li><li>比较</li></ol>'
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        p = browser.new_page(viewport={"width": 390, "height": 844})
        p.set_content(render_standard(parse(START + route)))
        assert (
            p.locator(".steps-route li").first.evaluate(
                "el=>getComputedStyle(el,'::after').display"
            )
            == "none"
        )


def test_dense_prose_review_is_only_advisory(tmp_path):
    draft = START + "<p>序列的选择</p><p>前文的作用</p><p>先后条件</p>"
    s, calls = session(tmp_path, [act("review", draft), act("submit")])
    s.run(T)
    assert "从「序列的选择」起有连续正文" in calls[1][0]
    assert (s.output / "draft.txt").read_text() == draft
    separated = draft.replace("<p>前文的作用</p>", group("comparison", 2))
    assert "起有连续正文" not in parse(separated).review_notes()


def long_blocks():
    return "\n".join(
        f'<p data-source-units="{uid}">{prefix}{"细节" * 75}</p>'
        for prefix, uid in [("先看甲", U), ("再看乙", V), ("条件改变", U)]
    )


def test_layout_feedback_uses_reading_width_and_breaks_at_a_short_paragraph():
    from video_report_agent.next_report.standard import dense_passages

    blocks = long_blocks()
    assert "先看甲" in dense_passages(parse(START + blocks))[0]
    for shorter in (blocks.replace("细节", "ab"), blocks.replace("细节" * 75, "过渡", 1)):
        assert not dense_passages(parse(START + shorter))
    split = blocks.replace("\n", "\n" + group("comparison", 2), 1)
    assert not dense_passages(parse(START + split))


@pytest.mark.parametrize("budget,enabled", [(1, True), (4, False), (4, None)])
def test_layout_only_uses_remaining_author_budget(tmp_path, budget, enabled):
    draft = START + "\n" + long_blocks()
    s, calls = session(tmp_path, [draft], budget=budget)
    s.run(T, check_layout=enabled)
    assert len(calls) == 1 and (s.output / "draft.txt").read_text() == draft


@pytest.mark.parametrize(
    "reply",
    [
        "malformed",
        act("submit", HEAD),
        act("edit", HEAD, start=1, end=4, submit=True),
        act("save", HEAD),
    ],
)
def test_invalid_optional_edit_keeps_author_submission(tmp_path, reply):
    draft = START + "\n" + long_blocks()
    s, calls = session(tmp_path, [draft, reply])
    s.run(T, check_layout=True)
    assert len(calls) == 2
    assert s.stages[-1]["status"] == "kept_submission"
    assert (s.output / "draft.txt").read_text() == draft


@pytest.mark.parametrize("action", ["edit", "revise"])
def test_layout_edit_cannot_replace_whole_article_while_retaining_ids(tmp_path, action):
    draft = START + "\n" + long_blocks()
    rewrite = f'<h1>新题</h1><p data-source-units="{U} {V}">一句话。</p>'
    reply = (
        act("edit", rewrite, start=1, end=4, submit=True)
        if action == "edit"
        else act("revise", "@@ 1-4\n" + rewrite, submit=True)
    )
    s, _ = session(tmp_path, [draft, reply])
    s.run(T, check_layout=True)
    assert s.stages[-1]["status"] == "kept_submission"
    assert "提示范围" in s.stages[-1]["reason"]
    assert (s.output / "draft.txt").read_text() == draft


def test_layout_cannot_omit_a_source_or_change_a_neighbor_on_the_same_line():
    from video_report_agent.next_report.standard import validate_layout_edit

    draft = START + long_blocks() + "<p>保留结尾。</p>"
    with pytest.raises(ValueError, match="提示范围"):
        validate_layout_edit(parse(draft), parse(draft.replace("保留结尾", "改动结尾")))
    with pytest.raises(ValueError, match="丢失原有来源"):
        validate_layout_edit(parse(draft), parse(draft.replace(long_blocks(), "<p>小结。</p>")))
    with pytest.raises(ValueError, match="不能增加章节"):
        validate_layout_edit(parse(draft), parse(draft.replace("<p>保留", "<h2>新增</h2><p>保留")))
    validate_layout_edit(parse(draft), parse(draft.replace(long_blocks(), group("comparison", 2))))


def test_layout_feedback_reserves_requested_illustration(tmp_path):
    draft = START + "\n" + long_blocks() + f'<p class="diagram" data-source-units="{U}">图解</p>'
    s, calls = session(tmp_path, [draft, "<svg/>"], budget=2)
    s.run(T, check_layout=True)
    assert s.stages[0]["dense_passages"] == 1
    assert s.calls[-1]["name"] == "diagram"
    assert len(calls) == 2


def test_explicit_review_does_not_trigger_a_second_layout_check(tmp_path):
    draft = START + "\n" + long_blocks()
    s, calls = session(tmp_path, [act("review", draft), act("submit")])
    s.run(T, check_layout=True)
    assert len(calls) == 2 and s.stages[-1]["status"] == "submitted"


def test_plain_text_index_keeps_utterances_and_canonical_clock(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import build_session, indexed_material

    seen = []

    def bind(chosen, prefix):
        def ask(model, effort, prompt, media, limit):
            assert prompt.startswith(prefix) and prompt.count("意见的依据") == 1
            assert "原文每行方括号" in prompt and "1.000–8.000" not in prompt
            return dict(
                model=model,
                status="completed",
                subscription=True,
                text=(
                    '<h1>题头</h1><p data-source-units="1">引入</p>\n'
                    '<h2>后续</h2><p data-source-units="2 3">讨论</p>'
                ),
            )

        seen.append(prefix)
        return ask

    monkeypatch.setattr(providers, "bind", bind)
    chosen = config.selection("gpt-6.2-sol", provider=config.CODEX)
    s = build_session(tmp_path / "out", chosen, transcript=T, strategy="agent", indexed=True)
    a = s.run(T)
    assert a.source.transcript == T
    assert seen == [indexed_material(T)]
    assert "[1] 原声一 <script>藏在转写里</script>\n[2] 原声二\n[3] 不同意见的依据" in seen[0]
    assert a.references == [[U], [V, "unit-000003"]]
    assert "00:17–01:42" in (s.output / "report.html").read_text()
    r = json.loads((s.output / "receipt.json").read_text())
    assert r["indexed"] and len(r["calls"]) == 1
    s = build_session(tmp_path / "swap", chosen, transcript=T, strategy="agent", indexed=True)
    with pytest.raises(ValueError, match="前缀"):
        s.run(T.replace("1.000–8.000", "5.000–8.000"))
    assert not s.calls


def test_ambiguous_index_keeps_verbatim_material(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import build_session, shared_material

    text = T + "[unit-01 | 130.000–140.000s] 重名\n"
    monkeypatch.setattr(providers, "bind", lambda spec, prefix: None)
    spec = config.selection("gpt-6.2-sol", provider=config.CODEX)
    s = build_session(tmp_path / "indexed", spec, transcript=text, strategy="agent", indexed=True)
    assert not s.indexed and s.shared == shared_material(text)
    for option in (dict(verify=True), dict(brief=True)):
        with pytest.raises(ValueError):
            build_session(
                tmp_path / "bad", spec, transcript=T, strategy="agent", indexed=True, **option
            )


def test_public_term_search_uses_the_same_numbering_as_the_article(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import build_session

    replies = iter(['{"action":"find","query":"原声二"}', HEAD.replace(U, "2")])

    def bind(chosen, prefix):
        def ask(model, effort, prompt, media, limit):
            assert prompt.startswith(prefix)
            return dict(model=model, subscription=True, text=next(replies), status="completed")

        return ask

    monkeypatch.setattr(providers, "bind", bind)
    spec = config.selection("gpt-6.2-sol", provider=config.CODEX)
    s = build_session(
        tmp_path / "out", spec, transcript=T, strategy="agent", indexed=True, terms=True
    )
    s.run(T)
    feedback = (s.output / "request-2.txt").read_text().split("匹配及邻文（最多十二条）")[-1]
    assert "[2] 原声二" in feedback and "unit-000002" not in feedback
    assert 'data-source-units="unit-000002"' in (s.output / "report.html").read_text()


def test_indexed_layout_only_inserts_headings(tmp_path):
    from video_report_agent.next_report.standard import dense_passages, validate_layout_edit
    from video_report_agent.report_runtime import indexed_material, shared_material

    draft = START + "\n" + long_blocks()
    lines = draft.splitlines()
    line = len(lines) - 1
    reply = act("revise", f"@@ {line}-{line}\n<h3>为什么？</h3>\n{lines[line - 1]}", submit=True)
    s, calls = session(
        tmp_path, [draft, reply], indexed=indexed_material(T), shared=shared_material(T)
    )
    article = s.run(T)
    assert len(calls) == 2 and not dense_passages(article)
    assert article.body.find("h3").text == "为什么？"
    with pytest.raises(ValueError, match="小标题"):
        validate_layout_edit(parse(draft), parse(draft.replace("细节", "变化")), headings_only=True)


@pytest.mark.parametrize("brief", [False, True])
def test_next_source_labels_and_description(tmp_path, brief):
    transcript = T.replace("；测试；", "；Fixture；").replace(
        "\n\n", "\n文字稿主来源：subtitle_track\nFixture\n\n"
    )
    s, _ = session(
        tmp_path,
        [START + f'<p data-source-units="{V}">说明</p>'],
        brief=brief,
        description="简介 <script>测试</script>",
    )
    s.run(transcript)
    html = (s.output / "report.html").read_text()
    assert "Fixture" not in html and "subtitle_track" not in html
    assert html.count("简介 &lt;script&gt;") == 1
    if brief:
        assert html.count("<details") == 1 and "<summary>更多详情</summary>" in html
        assert html.index("</main>") < html.index("<dt>视频简介") < html.index("<dt>视频来源")
        assert (
            html.index("Bilibili") < html.index("<dt>取材说明") < html.index("文字稿来源：平台字幕")
        )
    else:
        assert html.count("视频简介（展开）") == 1
        assert (
            html.index("说明</p>")
            < html.index("来源说明</summary>")
            < html.index("文字稿来源：平台字幕")
        )
        assert html.index("Bilibili") < html.index("视频简介（展开）") < html.index("说明</p>")


def test_unknown_source_marker_is_not_exposed():
    source = Evidence(T.replace("\n\n", "\n主文字稿来源: internal_fixture_id\n\n"))
    html = render(Article(HEAD, source, imported=False), origin="速览")
    assert "internal_fixture_id" not in html and "<dt>视频简介" not in html
    assert html.count("<summary>更多详情</summary>") == 1 and "<dt>视频来源" in html
    plain = Evidence("[unit-000001 | 1.000–8.000s] 测试")
    minimal = render(Article(HEAD, plain, imported=False), origin="速览")
    assert "<dt>视频来源" not in minimal and "<dt>取材说明" in minimal


def test_first_section_without_description_with_and_without_navigation():
    chapter = f'<h2>一</h2><p data-source-units="{V}">内容</p>'
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        for count in (1, 2):
            page = browser.new_page(offline=True)
            page.set_content(render_standard(parse(HEAD + chapter * count)))
            assert page.locator(".report-nav").count() == count - 1
            for width in (390, 1360):
                page.set_viewport_size({"width": width, "height": 800})
                assert page.locator("section").first.evaluate(
                    "s=>getComputedStyle(s).marginTop"
                ) == "26px"
            page.close()


def test_brief_description_refresh_preserves_single_disclosure(tmp_path):
    from video_report_agent.report_content import fill_video_description

    article = Article(HEAD, Evidence(T), imported=False)
    article.description = "原简介"
    report = tmp_path / "report.html"
    report.write_text(render(article, origin="速览"))
    metadata = tmp_path / "input.json"
    metadata.write_text(json.dumps({"description": "新简介 <原文>"}))
    fill_video_description(report, tmp_path)
    updated = report.read_text()
    fill_video_description(report, tmp_path)
    assert report.read_text() == updated
    assert updated.count("<details") == 1
    assert "原简介" not in updated and "新简介 &lt;原文&gt;" in updated
    metadata.write_text("{}")
    fill_video_description(report, tmp_path)
    assert "<dt>视频简介" not in report.read_text() and "<dt>视频来源" in report.read_text()


@pytest.mark.parametrize("failure", ["timeout", "503", "abort", "cancel"])
def test_layout_transport_cannot_lose_valid_manuscript(tmp_path, failure):
    import httpx

    draft = START + "\n" + long_blocks()

    def fail(prompt, parts):
        assert (s.output / "draft.txt").read_text() == draft
        if failure == "abort":
            return act("abort", reason="TRANSCRIPT_UNINTELLIGIBLE").strip()
        if failure == "cancel":
            (tmp_path / "cancel.requested").touch()
        if failure == "503":
            httpx.Response(503, request=httpx.Request("POST", "https://example.invalid")).raise_for_status()
        raise httpx.ReadTimeout("fixture")

    s, calls = session(tmp_path, [draft, fail], hosted=True, trace_root=tmp_path)
    s.fallback = {"model": "unused"}
    if failure == "cancel":
        with pytest.raises(httpx.ReadTimeout):
            s.run(T, check_layout=True)
        assert not (s.output / "report.html").exists()
        return
    s.run(T, check_layout=True)
    assert len(calls) == 2 and s.fallback
    assert s.stages[-1]["status"] == "kept_submission"
    assert (s.output / "draft.txt").read_text() == draft
    assert (s.output / "report.html").is_file()
    assert not list(s.output.glob("answer-*.txt"))


def test_deadline_skips_optional_layout_and_polish(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import attempts

    monkeypatch.setattr(attempts, "time_left", lambda: 45)
    draft = START + "\n" + long_blocks()
    s, calls = session(tmp_path, [draft], style_edit=True)
    s.run(T, check_layout=True)
    assert len(calls) == 1
    assert (s.output / "final.txt").read_text() == draft


def test_rounded_hour_does_not_wrap_to_zero():
    from types import SimpleNamespace
    from xml.etree.ElementTree import Element

    from video_report_agent.next_report.standard import _stamp

    source = SimpleNamespace(header=[], units={"unit-1": dict(start_ms=3590000, end_ms=3599500)})
    label = _stamp([Element("p", {"data-source-units": "unit-1"})], source)
    assert "00:59:50–01:00:00" in label


def test_disabled_illustration_does_not_reserve_layout_budget(tmp_path):
    draft = START + "\n" + long_blocks() + f'<p class="diagram" data-source-units="{U}">图解</p>'
    s, calls = session(tmp_path, [draft, act("submit")], budget=2, diagrams=False)
    s.run(T, check_layout=True)
    assert len(calls) == 2
    assert s.calls[-1]["name"] == "turn-2"
