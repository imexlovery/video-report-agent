from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

TEMPLATE = (
    Path(__file__).parents[1]
    / "src/video_report_agent/skills/video-report/assets/report-template.html"
)


def test_video_description_placeholder_reuses_source_details_contract():
    template = TEMPLATE.read_text()

    assert "{{VIDEO_DESCRIPTION}}" in template
    assert "<details><summary>来源说明</summary>{{SOURCES}}</details>" in template
    assert (
        ".video-description-text{white-space:pre-wrap;overflow-wrap:anywhere;"
        "word-break:break-word}"
    ) in template


def test_footer_keeps_report_label_left_and_domain_right():
    template = TEMPLATE.read_text()

    assert "footer{display:flex;align-items:baseline;justify-content:space-between;" in template
    assert (
        '<footer><span>视频报告·精读</span>'
        '<a class="footer-link" href="https://vreport.tri4t.xyz/">'
        "vreport.tri4t.xyz</a></footer>"
    ) in template
    assert ".footer-link,.footer-link:hover{color:inherit;text-decoration:underline}" in template


def test_header_contract_keeps_summary_and_full_source_metadata():
    template = TEMPLATE.read_text()

    assert '<p class="lead">{{LEAD}}</p>' in template
    assert '<p class="meta">{{ATTRIBUTION}}</p>' in template
    assert "导语固定保留" in template
    assert "实际平台；作者；《原视频完整标题》；可点击的原视频裸 URL" in template
    assert ".meta a{color:inherit;text-decoration:underline}" in template


def test_template_keeps_paper_white_and_canvas_light_gray():
    template = TEMPLATE.read_text()

    assert "--paper:#fff;--canvas:#f2f5f7;" in template


def test_standard_theme_follows_system_until_reader_selects(tmp_path):
    report = tmp_path / "report.html"
    report.write_text(TEMPLATE.read_text())
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(color_scheme="light")
        page.goto(report.as_uri())
        toggle = page.get_by_role("button", name="深色模式")
        assert page.locator(".paper .report-theme-toggle").count() == 0
        assert toggle.evaluate("element => getComputedStyle(element).position") == "fixed"
        assert toggle.get_attribute("aria-pressed") == "false"
        page.emulate_media(color_scheme="dark")
        page.wait_for_function("document.documentElement.dataset.reportTheme === 'dark'")
        assert toggle.get_attribute("aria-pressed") == "true"
        toggle.press("Enter")
        assert toggle.get_attribute("aria-pressed") == "false"
        page.reload()
        assert toggle.get_attribute("aria-pressed") == "false"
        assert (
            page.locator(".paper").evaluate("element => getComputedStyle(element).backgroundColor")
            == "rgb(255, 255, 255)"
        )
        toggle.click()
        page.emulate_media(media="print")
        assert not toggle.is_visible()
        assert (
            page.locator(".paper").evaluate("element => getComputedStyle(element).backgroundColor")
            == "rgb(255, 255, 255)"
        )


def test_standard_navigation_lives_outside_paper_and_hides_for_long_image():
    template = TEMPLATE.read_text()

    assert ".report-nav{counter-reset:report-nav;position:fixed;" in template
    assert "left:calc(50vw - 724px);" in template
    assert ".report-nav-title{display:block;" in template
    assert ".report-nav>a::before{content:counter(report-nav,decimal-leading-zero);" in template
    assert "@media(max-width:1194px){.report-nav{display:none}}" in template
    assert "@media print{.report-nav{display:none}}" in template
    assert '<nav class="report-nav" aria-label="章节导航">' in template
    assert '<span class="report-nav-title">目录</span>' in template


def test_standard_table_keeps_short_groups_together_in_data_columns():
    body = """
    <table><thead><tr><th scope="col">项目</th><th scope="col">方法</th>
      <th scope="col">条件</th></tr></thead><tbody>
      <tr><th scope="row">样品甲</th><td><span class="table-keep">颜色对照</span></td>
        <td>先用相同试剂处理，等待颜色稳定，再向其中加入
          <span class="table-keep">2–3 mL</span> 溶液并继续观察两分钟。</td></tr>
    </tbody></table>
    """
    template = TEMPLATE.read_text().replace("{{BODY}}", body)
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 920, "height": 900})
        page.set_content(template)
        groups = page.locator("td .table-keep").evaluate_all("""groups => groups.map(group => ({
            fragments: group.getClientRects().length,
            wrap: getComputedStyle(group).whiteSpace,
            fits: group.getBoundingClientRect().right <=
                group.closest('td').getBoundingClientRect().right
        }))""")
        assert groups == [{"fragments": 1, "wrap": "nowrap", "fits": True}] * 2
        assert page.locator("tbody td").last.evaluate(
            """cell => {
                const content = document.createRange();
                content.selectNodeContents(cell);
                return content.getBoundingClientRect().height >
                    parseFloat(getComputedStyle(cell).lineHeight);
            }"""
        )


@pytest.mark.parametrize("width", [390, 1440])
def test_bar_component_renders_visible_fills_at_declared_ratios(width):
    """Check the actual span geometry, including CSS cascade and mobile layout."""
    template = TEMPLATE.read_text()
    body = '<div class="bars">' + ''.join(
        f'<div class="bar"><div class="bar-head"><span class="bar-name">Item</span>'
        f'<span class="bar-value">{percent}</span></div>'
        f'<span class="bar-track"><span class="bar-fill" style="width:{percent}%">'
        '</span></span></div>'
        for percent in (25, 100)
    ) + '</div>'
    for name, value in {
        "TITLE": "Bar fixture", "SUBTITLE": "", "LEAD": "Comparable values",
        "ATTRIBUTION": "Synthetic source", "BODY": body,
        "SOURCES": "", "VIDEO_DESCRIPTION": "",
    }.items():
        template = template.replace("{{" + name + "}}", value)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": width, "height": 900})
            page.route("**/*", lambda route: route.abort())
            page.set_content(template)
            bars = page.locator(".bar-track").evaluate_all('''tracks => tracks.map(track => {
                const fill = track.querySelector('.bar-fill');
                const style = getComputedStyle(fill);
                return {track: track.getBoundingClientRect().toJSON(),
                    fill: fill.getBoundingClientRect().toJSON(),
                    display: style.display, visibility: style.visibility,
                    opacity: style.opacity, background: style.backgroundColor};
            })''')
            assert len(bars) == 2
            for bar, ratio in zip(bars, (0.25, 1)):
                assert bar["display"] == "block"
                assert bar["visibility"] == "visible" and bar["opacity"] == "1"
                assert bar["background"] != "rgba(0, 0, 0, 0)"
                assert bar["track"]["width"] > 0 and bar["track"]["height"] > 0
                assert bar["fill"]["width"] == pytest.approx(bar["track"]["width"] * ratio, abs=1)
                assert bar["fill"]["height"] == pytest.approx(bar["track"]["height"], abs=0.1)
        finally:
            browser.close()


def test_brief_template_fills_shared_delivery_contract(tmp_path):
    from video_report_agent.report_content import fill_video_description

    brief = TEMPLATE.with_name("brief-report-template.html").read_text()
    rendered = brief
    for name, value in {
        "TITLE": "Fixture", "SUBTITLE": "", "LEAD": "Source overview",
        "ATTRIBUTION": "Fixture source", "BODY": "<section>Body</section>",
        "SOURCES": "Fixture source mapping",
    }.items():
        rendered = rendered.replace("{{" + name + "}}", value)
    rendered = rendered.split("<!-- BRIEF_EXAMPLES_START")[0]
    report = tmp_path / "report.html"
    report.write_text(rendered)
    (tmp_path / "download").mkdir()
    (tmp_path / "download/source.info.json").write_text('{"description":"Original <source>"}')
    fill_video_description(report, tmp_path)
    html = report.read_text()
    assert "{{" not in html
    assert "Original &lt;source&gt;" in html
    assert "视频报告·速览" in html
    assert 'href="https://vreport.tri4t.xyz/"' in html
    assert 'class="brief-paper"' in html


def test_relation_components_keep_long_content_visible_in_export(tmp_path):
    """Real CSP/export path, long labels, an omitted unit label and print."""
    import re

    from video_report_agent.report_image import render_report_image
    template = TEMPLATE.read_text()
    body = re.search(r'<!-- Standard 关系组件示例：(.*?)-->', template, re.S).group(1)
    # Each complete example occupies one template line, including nested containers.
    blocks = [line for line in body.splitlines() if line.startswith((
        '<dl class="definitions">', '<div class="mapping">',
        '<div class="stats stats-counts">', '<ol class="steps steps-route">',
        '<div class="branches">',
    ))]
    assert len(blocks) == 5
    content = ''.join(blocks).replace('带单位的测量值', '条件与范围必须完整保留' * 15)
    content = content.replace('统一单位的数值', '结果解释与单位' * 18)
    content = content.replace('单位换算', '性质与活性预测')
    content = content.replace('<small>个</small>', '', 1)
    html = re.sub(r'<!--.*?-->', '', template, flags=re.S)
    html = html.replace('{{BODY}}', content)
    html = re.sub(r'\{\{\w+\}\}', '', html)
    (tmp_path / 'report.html').write_text(html)
    def check(page, errors):
        assert not errors
        for media in ['screen', 'print']:
            page.emulate_media(media=media)
            assert page.locator('.mapping-row').inner_text().count('条件与范围必须完整保留') == 15
            assert page.evaluate("""() => [...document.querySelectorAll(
                '.mapping-row>*,.definitions dd,.steps-route>li,.branches li'
            )].every(e => e.scrollWidth <= e.clientWidth + 2
                && e.scrollHeight <= e.clientHeight + 2)""")
            assert page.locator('.mapping-task').evaluate(
                'e=>e.getBoundingClientRect().height<=parseFloat(getComputedStyle(e).lineHeight)+1'
            )
            centers = page.evaluate("""() => [...document.querySelectorAll(
                '.stats-counts>.stat'
            )].map(e => {
                const box=e.getBoundingClientRect();
                const r=document.createRange();
                r.selectNodeContents(e.querySelector('.count-amount'));
                const label=document.createRange();
                label.selectNodeContents(e.querySelector('.caption'));
                const caption=label.getBoundingClientRect();
                const text=r.getBoundingClientRect();
                return {cell:(box.left+box.right)/2, text:(text.left+text.right)/2,
                    label:(caption.left+caption.right)/2};
            })""")
            assert len(centers) == 3
            assert all(abs(c['cell'] - c['text']) < 1 for c in centers)
            assert all(abs(c['cell'] - c['label']) < 1 for c in centers)
            gaps = [centers[i+1]['cell'] - centers[i]['cell'] for i in range(2)]
            assert abs(gaps[0] - gaps[1]) < 1
    assert render_report_image(tmp_path, on_page=check).is_file()
