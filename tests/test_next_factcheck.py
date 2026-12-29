"""Evidence checks run within the writer's budget and never edit the figure."""

import json
import threading

import httpx
import pytest
from next_fixtures import ASTRA, change
from test_next_agent import act, session
from test_next_illustration import FIG, SVG
from test_next_standard import T

from video_report_agent.report_runtime import api, config, indexed_material, shared_material
from video_report_agent.report_runtime.factcheck import excerpts

DRAFT = (
    '<h1>标题</h1>\n<p data-source-units="1">有两组。</p>\n<p data-source-units="2">另一项。</p>'
)
PATCH = dict(line=2, refs=[3], why="结论对应第三句", old="两组", new="三组")


def writer(tmp_path, answers, **kw):
    return session(
        tmp_path, answers, terms=True, indexed=indexed_material(T), shared=shared_material(T), **kw
    )


@pytest.mark.parametrize(
    "status,reason,expected",
    [
        ("incomplete", "max_output_tokens", "max_output_tokens"),
        ("incomplete", "content_filter", "output_content_rejected"),
        ("incomplete", "private-provider-text", "incomplete_response"),
        ("incomplete", None, "incomplete_response"),
        ("failed", "context_length_exceeded", "context_length_exceeded"),
        ("failed", "private-provider-code", "unknown_provider_failure"),
        ("failed", "server_error", "server_error"),
    ],
)
def test_hosted_check_records_only_confirmed_reasons(
    tmp_path, monkeypatch, status, reason, expected
):
    sent = []

    async def send(client, request, **kwargs):
        sent.append(json.loads(request.content))
        check = len(sent) == 2
        response = dict(
            model="gpt-6.2-sol",
            status=status if check else "completed",
            output=[
                dict(
                    type="message",
                    content=[
                        dict(
                            type="output_text",
                            text="private-partial-answer"
                            if check
                            else act("submit", DRAFT, check=[1]),
                        )
                    ],
                )
            ],
            usage=dict(input_tokens=100, output_tokens=4096 if check else 100),
        )
        if check and status == "failed":
            response["error"] = {"code": reason, "message": "private-error"}
        elif check and reason:
            response["incomplete_details"] = {"reason": reason}
        event = dict(type="response." + response["status"], response=response)
        return httpx.Response(200, request=request, text="data: " + json.dumps(event) + "\n\n")

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    s, _ = writer(tmp_path, [], hosted=True, trace_root=tmp_path, model="gpt-6.2-sol")
    s.backend = api.responses("private-fixture")
    s.effort = "high"
    s.run(T)
    assert [r["reasoning"]["effort"] for r in sent] == ["high", "low"]
    assert sent[1]["max_output_tokens"] == 4096
    assert s.effort == "high"
    assert (s.output / "report.html").is_file()
    assert (s.output / "before-check.txt").read_bytes() == (s.output / "draft.txt").read_bytes()
    receipt = json.loads((s.output / "receipt.json").read_text())
    events = (tmp_path / "model-attempts.jsonl").read_text()
    trace = (tmp_path / "run.trace.jsonl").read_text()
    assert "private-" not in events + trace + json.dumps(receipt)
    started, finished, task = [json.loads(line) for line in events.splitlines()][-3:]
    assert started["operation"] == "check" and started["thinking"] == "low"
    assert started["requested_output_limit"] == finished["usage"]["output"] == 4096
    assert finished["stop_reason"] == "error" and task["success"]
    assert (finished["failure_category"] == "output_token_limit") == (reason == "max_output_tokens")
    stage = next(
        e
        for e in map(json.loads, trace.splitlines())
        if e.get("stage") == "check" and e["type"] == "stage_end"
    )
    assert stage["outcome"] == "fallback:original"
    for row in (finished, stage, receipt["calls"][-1], receipt["stages"][-1]):
        assert row["failure_reason"] == expected


@pytest.mark.parametrize(
    "level,override,expected",
    [
        ("medium", "low", "low"),
        ("high", None, "high"),
        ("none", None, "none"),
        ("minimal", None, "minimal"),
        ("default", None, "default"),
    ],
)
def test_check_honors_stage_override_or_keeps_selected_effort(tmp_path, level, override, expected):
    change(
        config.RESPONSES,
        ASTRA,
        efforts=["low", "medium"] if override else ([] if level == "default" else [level]),
        effort=level,
        stage_efforts={"check": override} if override else {},
    )
    s, _ = writer(tmp_path, [act("submit", DRAFT, check=[1]), "[]"])
    s.effort = config.selection(ASTRA, level, provider=config.RESPONSES)["thinking"]
    s.run(T)
    assert [row["thinking"] for row in s.calls] == [level, expected]
    assert s.stages[-1]["status"] == "kept"


def test_check_rejects_stage_effort_outside_configured_levels():
    change(config.RESPONSES, ASTRA, efforts=["high"], effort="high", stage_efforts={})
    assert config.selection(ASTRA, provider=config.RESPONSES)["thinking"] == "high"
    change(config.RESPONSES, ASTRA, stage_efforts={"check": "low"})
    with pytest.raises(ValueError, match="models.json 格式错误"):
        config.selection(ASTRA, provider=config.RESPONSES)


@pytest.mark.parametrize(
    "code,detail",
    [
        ("insufficient_quota", "insufficient_quota"),
        ("private-provider-code", "transient_provider_failure"),
    ],
)
def test_check_http_failure_preserves_only_safe_code(tmp_path, code, detail):
    s, _ = writer(tmp_path, [act("submit", DRAFT, check=[1])], hosted=True, trace_root=tmp_path)
    write = s.backend

    def respond(model, effort, prompt, media, limit):
        if "你在核对" not in prompt:
            return write(model, effort, prompt, media, limit)
        response = httpx.Response(
            429,
            request=httpx.Request("POST", "https://private-host.invalid"),
            json={"error": {"code": code, "message": "private-message"}},
        )
        response.raise_for_status()

    s.backend = respond
    s.run(T)
    assert s.stages[-1]["failure_reason"] == detail
    events = (tmp_path / "model-attempts.jsonl").read_text()
    assert "private-" not in events
    assert json.loads(events.splitlines()[-2])["http_status"] == 429


def test_check_selected_claim_preserves_other_text(tmp_path):
    s, calls = writer(tmp_path, [act("submit", DRAFT, check=[1]), json.dumps([PATCH])])
    s.run(T)
    assert len(calls) == 2 and "不同意见的依据" in calls[1][0]
    assert "另一项" not in calls[1][0] and "标题" not in calls[1][0].split('{"稿件":')[-1]
    before = (s.output / "before-check.txt").read_text()
    after = (s.output / "draft.txt").read_text()
    assert after == before.replace("两组", "三组").replace("unit-000001", "unit-000001 unit-000003")
    assert s.stages[-1]["changed"] == [2]
    assert (s.output / "report.html").is_file()


@pytest.mark.parametrize(
    "bad",
    [
        {"line": 3, "old": "另一项"},
        {"refs": [98]},
        {"old": "并不存在"},
        {"new": "<img>"},
        {"old": "unit-000001"},
        {"new": ""},
        {"why": ""},
        {"refs": []},
    ],
)
def test_reject_unsafe_or_unsubstantiated_patch(tmp_path, bad):
    s, _ = writer(tmp_path, [act("submit", DRAFT, check=[1]), json.dumps([{**PATCH, **bad}])])
    s.run(T)
    assert s.stages[-1]["status"] == "fallback:original"
    assert s.stages[-1]["failure_reason"] == "no_valid_edits"
    assert (s.output / "before-check.txt").read_bytes() == (s.output / "draft.txt").read_bytes()


@pytest.mark.parametrize(
    "reply,reason",
    [
        ("[]", None),
        ("junk", "invalid_check_json"),
        ("{}", "invalid_check_format"),
        ("  ", "empty_response"),
    ],
)
def test_confirm_or_fail_without_rewrite(tmp_path, reply, reason):
    s, _ = writer(tmp_path, [act("submit", DRAFT, check=[1]), reply])
    s.run(T)
    assert s.stages[-1]["status"] == ("fallback:original" if reason else "kept")
    assert s.stages[-1].get("failure_reason") == reason
    assert (s.output / "before-check.txt").read_bytes() == (s.output / "draft.txt").read_bytes()


def test_budget_reserves_drawing_and_style(tmp_path):
    s, calls = writer(
        tmp_path,
        [act("submit", DRAFT + "\n" + FIG, check=[1]), SVG, "[]"],
        budget=3,
        style_edit=True,
    )
    s.run(T)
    assert len(calls) == 3
    assert [c["name"] for c in s.calls] == ["turn-1", "diagram", "style"]
    assert s.stages[1]["status"] == "skip:budget"


def test_protected_rows_and_unrequested_checks(tmp_path):
    s, calls = writer(tmp_path, [act("submit", DRAFT + "\n" + FIG, check=[999]), SVG])
    s.run(T)
    assert len(calls) == 2 and s.stages[1]["status"] == "skip:no_excerpt"
    rows, _, _ = excerpts(
        FIG + '\n<p data-source-units="unit-000001"><code>例子</code></p>', s.source.units, [1]
    )
    assert not rows


def test_codex_drawing_and_check_can_overlap_without_mixing_artifacts(tmp_path, monkeypatch):
    s, _ = writer(tmp_path, [], budget=3)
    s.provider = config.CODEX
    s.effort = "high"
    sync = threading.Barrier(2, timeout=5)

    def respond(model, effort, prompt, media, limit):
        assert effort == ("low" if "你在核对" in prompt else "high")
        if "当前任务是选择下一步" in prompt:
            text = act("submit", DRAFT + "\n" + FIG, check=[1])
        else:
            sync.wait()
            if "你在核对" in prompt:
                assert "流程说明" not in prompt and "另一项" not in prompt
                text = json.dumps([PATCH])
            else:
                assert limit == 3251
                assert "有两组" not in prompt
                text = SVG
        return dict(
            model=model,
            status="completed",
            subscription=True,
            text=text,
            usage=dict(input_tokens=10, output_tokens=10),
        )

    s.backend = respond
    from video_report_agent.report_runtime import scope

    row = config.profile(s.provider, s.model).model_copy(update={"budgets": {"diagram": 3251}})
    with scope.bind(row):
        s.run(T)
    html = (s.output / "report.html").read_text()
    assert "三组" in html and "data:image/svg+xml" in html
    receipt = json.loads((s.output / "receipt.json").read_text())
    assert {x["name"] for x in receipt["calls"]} == {"turn-1", "diagram", "check"}
    for i, call in enumerate(receipt["calls"], 1):
        reply = (s.output / f"answer-{i}.txt").read_text()
        if call["name"] == "diagram":
            assert reply == SVG
        if call["name"] == "check":
            assert json.loads(reply) == [PATCH]


def test_no_query_without_permission(tmp_path):
    s, calls = session(
        tmp_path,
        [act("submit", DRAFT, check=[1]), DRAFT],
        indexed=indexed_material(T),
        shared=shared_material(T),
    )
    s.run(T)
    assert '"check":' not in calls[0][0]
    assert [x["name"] for x in s.calls] == ["turn-1", "turn-2"]


def test_two_distant_windows_per_row_and_restricted_refs(tmp_path):
    text = "\n".join(f"[unit-{n:06d} | {n}.0–{n + 1}.0s] 材料{n}" for n in range(1, 60))
    draft = DRAFT.replace('units="1"', 'units="1 30"').replace('units="2"', 'units="55"')
    s, calls = session(
        tmp_path,
        [act("submit", draft, check=[1, 30, 55]), json.dumps([{**PATCH, "refs": [55]}])],
        indexed=indexed_material(text),
        shared=shared_material(text),
        terms=True,
    )
    s.run(text)
    data = json.loads(calls[1][0][calls[1][0].index('{"稿件"') :])
    assert set(data["稿件"]["2"]["可用原句"]) == set(range(1, 6)) | set(range(26, 35))
    assert 55 in data["稿件"]["3"]["可用原句"]
    assert s.stages[-1]["status"] == "fallback:original"
    assert "有两组" in (s.output / "draft.txt").read_text()
    events = [json.loads(line) for line in (s.output / "run.trace.jsonl").read_text().splitlines()]
    assert any(e["stage"] == "check" and e.get("outcome") == "fallback:original" for e in events)


@pytest.mark.parametrize(
    "content,old", [("111元", "11"), ("111元", "1"), ("112元", "12"), ("AT&amp;T", "amp")]
)
def test_ambiguous_anchors(tmp_path, content, old):
    draft = DRAFT.replace("两组", content)
    s, _ = writer(tmp_path, [act("submit", draft, check=[1]), json.dumps([{**PATCH, "old": old}])])
    s.run(T)
    assert (s.output / "before-check.txt").read_bytes() == (s.output / "draft.txt").read_bytes()


def test_protected_media_classes_and_nested_titles():
    from video_report_agent.report_runtime.factcheck import eligible

    assert not eligible(FIG.replace('class="diagram"', 'class="diagram "'))
    assert not eligible('<div data-source-units="unit-1"><h3>标题</h3><p>正文</p></div>')


def test_numeric_antecedent_needs_more_than_adjacency(tmp_path):
    text = T.replace("不同意见的依据", "改用这种方案后少了30%")
    patch = {**PATCH, "old": "这项措施节省30%", "new": "合并批次节省30%"}
    draft = DRAFT.replace("有两组", patch["old"])
    s, _ = session(
        tmp_path,
        [act("submit", draft, check=[1]), json.dumps([patch])],
        indexed=indexed_material(text),
        shared=shared_material(text),
        terms=True,
    )
    s.run(text)
    assert s.stages[-1]["ambiguous"] == [2]
    assert patch["old"] in (s.output / "draft.txt").read_text()
