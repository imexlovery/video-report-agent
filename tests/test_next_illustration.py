"""Exercise optional Next illustration, local evidence and disclosure controls."""

import json

import httpx
import pytest
from playwright.sync_api import sync_playwright
from test_next_agent import TEXT, U, session
from test_next_bridge import URL, source
from test_next_standard import HEAD, START, T, group, parse

from video_report_agent import pipeline
from video_report_agent.next_report.render import Article, render
from video_report_agent.next_report.standard import render_standard
from video_report_agent.report_runtime import config
from video_report_agent.report_runtime.drawing import static_svg

FIG = f'<p class="diagram" data-source-units="{U}">流程说明。</p>'
SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 700 200">'
    '<text x="30" y="40">真实输入</text></svg>'
)


def test_only_final_submission_draws_and_only_sends_local_evidence(tmp_path):
    s, calls = session(tmp_path, ['{"action":"save"}\n' + START + FIG, '{"action":"submit"}', SVG])
    a = s.run(T)
    assert [c["name"] for c in s.calls] == ["turn-1", "turn-2", "diagram"]
    assert s.stages[-1]["status"] == "ok"
    assert "原声一" in calls[-1][0] and "原声二" not in calls[-1][0]
    assert "流程说明。" in calls[-1][0] and calls[-1][1] == []
    assert "图示" in calls[0][0]
    assert s.calls[-1]["cost"]["total_usd"]
    for public in (True, False):
        page = render_standard(a, public=public)
        assert page.count("data:image/svg+xml;base64,") == 1 and "流程说明。" in page
        assert "<text x=" not in page
        if public:
            assert "<script" not in page and "原声二" not in page
        restored = Article(page, a.source, imported=True)
        assert "流程说明。" in restored.html and restored.references == a.references


@pytest.mark.parametrize(
    "options,status", [({"budget": 1}, "skip:budget"), ({"diagrams": False}, "skip:disabled")]
)
def test_diagram_permissions_never_create_an_extra_call(tmp_path, options, status):
    s, calls = session(tmp_path, [HEAD + FIG], **options)
    s.run(TEXT)
    assert len(calls) == 1 and s.stages[-1]["status"] == status
    assert "独立绘图" not in calls[0][0]
    page = (s.output / "report.html").read_text()
    assert "流程说明。" in page and "data:image/svg+xml;base64," not in page


def test_brief_has_no_draw_action(tmp_path):
    s, calls = session(tmp_path, [HEAD], brief=True)
    s.run(T)
    assert len(calls) == 1 and "独立绘图" not in calls[0][0]


@pytest.mark.parametrize(
    "svg",
    [
        SVG.replace(" x=", ' style="background:url(https://bad.invalid)" x='),
        SVG.replace(" x=", ' href="https://bad.invalid" x='),
        SVG.replace(" x=", ' onload="x" x='),
        SVG.replace(" x=", ' fill="url(https://bad.invalid)" x='),
        SVG.replace("700", "NaN"),
        "<!DOCTYPE svg>" + SVG,
    ],
)
def test_diagram_refuses_active_markup(svg):
    with pytest.raises(ValueError):
        static_svg(svg)


@pytest.mark.parametrize("tag", ["script", "foreignObject", "animate", "image", "use"])
def test_diagram_refuses_unsupported_nodes_alongside_visible_text(tag):
    svg = SVG.replace("</svg>", f"<{tag}/></svg>")
    with pytest.raises(ValueError, match="图示含不支持的元素"):
        static_svg(svg)


def test_drawing_failure_still_delivers_validated_body_and_usage(tmp_path):
    def fail(*a):
        raise httpx.ReadTimeout("test")

    s, calls = session(tmp_path, [HEAD + FIG, fail])
    s.run(T)
    r = json.loads((s.output / "receipt.json").read_text())
    assert r["status"] == "ok" and len(calls) == 2
    assert r["stages"][-1]["status"] == "fallback:text"
    assert r["calls"][-1]["status"] == "failed" and not r["priced"]
    assert "流程说明。" in (s.output / "report.html").read_text()


def test_only_one_anchored_illustration():
    for invalid in (FIG + FIG, '<p class="diagram">无来源</p>', "<div>" + FIG + "</div>"):
        with pytest.raises(ValueError, match="图"):
            parse(HEAD + invalid)


@pytest.mark.parametrize("flag", [False, True])
def test_next_switch_frozen_separately_from_pi(tmp_path, monkeypatch, flag):
    monkeypatch.setenv("VREPORT_MODEL", "codex-gpt-6.2-sol")
    monkeypatch.setattr(config, "login", lambda: "test")
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        diagrams=flag,
        next_style_edit=flag,
        transcript_mode="auto",
        prepared_source=source(),
    )
    saved = json.loads((run / "input.json").read_text())
    assert saved["next_runtime"]["diagrams"] is flag
    assert saved["next_runtime"].get("style_edit", False) is flag and not saved["style_edit"]
    assert not saved["diagrams"] and "diagram_model_selection" not in saved


def test_disclosures_and_zoom_without_source_panel(tmp_path):
    transcript = T.replace("\n\n", "\n文字稿主来源：bilibili_ai\n\n")
    transcript += "".join(
        f"[unit-{i:06d} | {i + 100}.000–{i + 101}.000s] 文字{i}\n" for i in range(4, 78)
    )
    s, _ = session(
        tmp_path,
        [
            START
            + group("mapping", 3)
            + group("tiles", 5)
            + group("evidence", 2, "示例" * 70)
            + FIG,
            SVG,
        ],
        description="真实简介\n<script>untrusted</script>",
    )
    a = s.run(transcript)
    html = render(a, origin="精读")
    assert "<script>untrusted" not in html
    from video_report_agent.inspect_report import PAGE_CHECK

    with sync_playwright() as pw, pw.chromium.launch() as b:
        for width in (390, 846, 1440):
            p = b.new_page(viewport=dict(width=width, height=900), offline=True)
            p.set_default_timeout(3000)
            errors = []
            p.on("pageerror", lambda e: errors.append(str(e)))
            p.set_content(html)
            assert p.evaluate(PAGE_CHECK)["diagram_count"] == 1
            assert "文字稿主来源" not in p.locator("p.meta").inner_text()
            assert p.locator("main details>summary").all_text_contents() == [
                "视频简介（展开）",
                "来源说明",
            ]
            assert "B 站 AI 字幕" in p.locator("main details").last.text_content()
            assert p.locator(".mapping-row").count() == 3 and p.locator(".category").count() == 5
            assert p.locator(".evidence-full").count() == 1
            assert p.locator(".next-diagram").evaluate(
                "i=>i.naturalWidth>0 && i.width<=i.parentElement.clientWidth"
            )
            p.locator(".next-diagram").click()
            assert p.locator(".report-figure.zoom").count() == 1
            p.locator(".next-diagram").press("Enter")
            assert p.locator(".report-figure.zoom").count() == 0
            assert p.locator(".cite,.open,dialog,#sources,#rows,#query").count() == 0
            assert "文字77" not in html and "看上下文" not in html
            assert p.evaluate("document.documentElement.scrollWidth<=innerWidth+1")
            assert not errors
            p.close()


def test_benchmark_observes_diagram_setting_and_evidence(tmp_path):
    from video_report_agent.report_eval.browser import render as snapshots
    from video_report_agent.report_eval.runner import record_settings

    s, _ = session(tmp_path, [START + FIG, SVG])
    s.run(TEXT)
    meta = dict(
        diagrams=False, report_mode="standard", next_runtime={"strategy": "agent", "diagrams": True}
    )
    (s.output / "input.json").write_text(json.dumps(meta))
    v = {}
    record_settings({}, v, s.output)
    assert v["settings"]["diagrams"] is True
    data = snapshots(s.output / "report.html", tmp_path)
    assert data["blocks"]["g1"]["source_units"] == U
    assert len([key for key in data["blocks"] if key.startswith("g")]) == 1


def test_corrupt_transport_does_not_lose_the_body(tmp_path):
    def broken(*args):
        raise AttributeError("invalid tool response")

    s, _ = session(tmp_path, [HEAD + FIG, broken])
    s.run(TEXT)
    assert s.stages[-1]["status"] == "fallback:text"
    assert (s.output / "report.html").is_file()


def test_reject_empty_and_pathological_svg():
    with pytest.raises(ValueError):
        static_svg('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 700 200"></svg>')
    with pytest.raises(ValueError):
        static_svg(SVG.replace("700 200", "1 4096"))


def test_uncertain_native_observation_cannot_be_the_only_evidence(tmp_path):
    from video_report_agent.report_runtime.drawing import draw

    obs = dict(
        id="av-1",
        unit_id=U,
        quote="原声一",
        start_ms=1100,
        end_ms=2000,
        text="不清楚",
        status="uncertain",
        channel="subtitle",
    )
    from video_report_agent.next_report.evidence import Evidence

    ev = Evidence(T, json.dumps([obs]))
    a = Article(
        HEAD + FIG.replace("<p ", '<p data-source-evidence="av-1" '),
        ev,
        imported=False,
        standard=True,
    )
    s, calls = session(tmp_path, [], native=True)
    assert draw(s, a) == "skip:no_local_evidence"
    assert calls == []


def test_report_keeps_identifiers_not_transcript(tmp_path):
    refs = "unit-000077 unit-000004 unit-000005 unit-000006 unit-000007"
    transcript = T + "".join(
        f"[unit-{i:06d} | {100 + i}.000–{101 + i}.000s] 样本第{i}行\n" for i in range(4, 130)
    )
    s, _ = session(tmp_path, [HEAD.replace(U, refs)])
    s.run(transcript)
    html = (s.output / "report.html").read_text()
    assert refs in html
    assert not any(x in html for x in ("样本第", "对照原文", "本段出处", "openSources", "<dialog"))


def test_independent_style_after_drawing(tmp_path):
    def edit(prompt, media):
        assert not media and "流程说明。" not in prompt and "unit-000001" not in prompt
        slots = json.loads(prompt.splitlines()[-1])
        key = next(i for i, text in slots.items() if "视频里提到" in text)
        return json.dumps([[key, "视频里提到，天空很蓝", "天空很蓝"]])

    draft = HEAD + FIG + f'<p data-source-units="{U}">视频里提到，天空很蓝。</p>'
    s, _ = session(tmp_path, [draft, SVG, edit], style_edit=True)
    s.run(T)
    assert [c["name"] for c in s.calls] == ["turn-1", "diagram", "style"]
    assert s.stages[-1]["status"] == "applied"
    assert (s.output / "draft.txt").read_text() == draft
    assert (s.output / "final.txt").read_text() == draft.replace("视频里提到，", "")
    html = (s.output / "report.html").read_text()
    assert "data:image/svg+xml" in html and "视频里提到" not in html


@pytest.mark.parametrize(
    "answer,status", [("[]", "unchanged"), ("bad", "fallback:original"), (None, "skip:budget")]
)
def test_style_fallback(tmp_path, answer, status):
    s, _ = session(tmp_path, [HEAD, answer], style_edit=True, budget=2 if answer else 1)
    s.run(T)
    assert s.stages[-1]["status"] == status
    assert (s.output / "final.txt").read_text() == HEAD


def test_style_patch_guards():
    from video_report_agent.report_runtime.polish import editable, patch

    draft = "<h1>标题</h1><p>我们可能只需要10分钟。</p><p>天空很蓝。</p>"
    slots = editable(draft)
    a, b = slots
    for new in ["20分钟", "我可能只需要10分钟", "<b>10分钟</b>", "我们可能只需要20分钟"]:
        answer = json.dumps([[a, "我们可能只需要10分钟", new], [b, "天空很蓝", "天很蓝"]])
        assert patch(draft, slots, answer) == draft.replace("天空", "天")


@pytest.mark.parametrize(
    "old,new",
    [("们认为", "认为"), ("能做到", "以做到"), ("三万元", "五万元"), ("成本", "BBC报道成本")],
)
def test_style_checks_complete_slot(old, new):
    from video_report_agent.report_runtime.polish import editable, patch

    draft = "<p>我们认为他可能做到，成本至少三万元。</p>"
    slots = editable(draft)
    assert patch(draft, slots, json.dumps([[next(iter(slots)), old, new]])) == draft


def test_style_transport_error_keeps_drawing(tmp_path):
    def malformed(*args):
        raise AttributeError("invalid provider response")

    session_, _ = session(tmp_path, [HEAD + FIG, SVG, malformed], style_edit=True)
    session_.run(T)
    assert session_.stages[-1]["status"] == "fallback:original"
    assert session_.calls[-1]["status"] == "failed"
    assert "data:image/svg+xml" in (session_.output / "report.html").read_text()
    assert (session_.output / "final.txt").read_text() == HEAD + FIG


def test_style_keeps_hypothetical_scope(tmp_path):
    draft = HEAD + f'<p data-source-units="{U}">这是一个假设情境。</p>'

    def suggest(prompt, parts):
        slots = json.loads(prompt.splitlines()[-1])
        key = next(i for i, text in slots.items() if "假设" in text)
        return json.dumps([[key, "假设情境", "实际情境"]])

    s, _ = session(tmp_path, [draft, suggest], style_edit=True)
    s.run(T)
    assert (s.output / "final.txt").read_text() == draft


def test_malformed_svg_falls_back_after_a_completed_drawing_call(tmp_path):
    session_under_test, _ = session(tmp_path, [HEAD + FIG, SVG.removesuffix("</svg>")])
    session_under_test.run(T)
    receipt = json.loads((session_under_test.output / "receipt.json").read_text())
    assert receipt["status"] == "ok"
    assert receipt["calls"][-1]["name"] == "diagram"
    assert receipt["calls"][-1]["status"] == "ok"
    assert receipt["stages"][-1]["status"] == "fallback:text"
    html = (session_under_test.output / "report.html").read_text()
    assert "流程说明。" in html and "data:image/svg+xml;base64," not in html


def test_style_dynamic_budget_and_fallback_reason(tmp_path):
    from video_report_agent.report_runtime import config, models, scope

    long_para = '<p data-source-units="unit-000001">' + ("这是一段很长的正文内容。" * 600) + "</p>"
    draft = HEAD + long_para
    row = models.Profile(
        provider=config.RESPONSES,
        model="gpt-6.3-astra",
        base_url="https://api.openai.com/v1",
        api_key="test-only",
        effort="medium",
        inputs=["text", "image", "audio", "video"],
        efforts=["low", "medium", "high"],
        max_output_tokens=16000,
    )
    limits = []

    def respond(model, effort, prompt, media, limit):
        limits.append(limit)
        if "你是独立中文校订" in prompt:
            return dict(
                model=model,
                text="",
                status="incomplete",
                failure="max_output_tokens",
                usage=dict(input_tokens=10, output_tokens=limit),
            )
        return dict(
            model=model,
            text=draft,
            status="completed",
            usage=dict(input_tokens=10, output_tokens=20),
        )

    from video_report_agent.report_runtime import Session

    with scope.bind(models.Route(primary=row)):
        s = Session(
            tmp_path / "next",
            respond,
            "gpt-6.3-astra",
            "medium",
            provider=config.RESPONSES,
            strategy="agent",
            style_edit=True,
            trace_root=tmp_path,
        )
        s.run(T)
    assert limits[1] > 2000 and limits[1] <= 6000
    assert s.stages[-1]["status"] == "fallback:original"
    assert s.stages[-1]["failure_reason"] == "output_token_limit"
    events = [json.loads(line) for line in (tmp_path / "run.trace.jsonl").read_text().splitlines()]
    end = next(e for e in events if e.get("stage") == "style" and e.get("type") == "stage_end")
    assert end["failure_reason"] == "output_token_limit"


def test_style_explicit_budget_and_deadline_reason(tmp_path, monkeypatch):
    from video_report_agent.report_runtime import Session, attempts, config, models, scope

    long_para = '<p data-source-units="unit-000001">' + ("这是一段很长的正文内容。" * 600) + "</p>"
    draft = HEAD + long_para
    pinned = models.Profile(
        provider=config.RESPONSES,
        model="gpt-6.3-astra",
        base_url="https://api.openai.com/v1",
        api_key="test-only",
        effort="medium",
        inputs=["text", "image", "audio", "video"],
        efforts=["low", "medium", "high"],
        max_output_tokens=16000,
        budgets={"style": 2345},
    )
    limits = []

    def respond(model, effort, prompt, media, limit):
        limits.append(limit)
        return dict(
            model=model,
            text="[]" if "你是独立中文校订" in prompt else draft,
            status="completed",
            usage=dict(input_tokens=10, output_tokens=20),
        )

    with scope.bind(models.Route(primary=pinned)):
        s = Session(
            tmp_path / "pinned",
            respond,
            "gpt-6.3-astra",
            "medium",
            provider=config.RESPONSES,
            strategy="agent",
            style_edit=True,
            trace_root=tmp_path / "pinned",
        )
        s.run(T)
    assert limits[1] == 2345

    unpinned = pinned.model_copy(update={"budgets": {}})
    monkeypatch.setattr(attempts, "time_left", lambda: 60)
    with scope.bind(models.Route(primary=unpinned)):
        s2 = Session(
            tmp_path / "deadline",
            respond,
            "gpt-6.3-astra",
            "medium",
            provider=config.RESPONSES,
            strategy="agent",
            style_edit=True,
            trace_root=tmp_path / "deadline",
        )
        s2.run(T)
    assert s2.stages[-1]["status"] == "fallback:original"
    assert s2.stages[-1]["failure_reason"] == "execution_timeout"
