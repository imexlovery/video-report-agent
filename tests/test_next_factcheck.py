"""Evidence checks run within the writer's budget and never edit the figure."""

import json
import threading

import pytest
from test_next_agent import act, session
from test_next_illustration import FIG, SVG
from test_next_standard import T

from video_report_agent.report_runtime import config, indexed_material, shared_material
from video_report_agent.report_runtime.factcheck import excerpts

DRAFT = (
    '<h1>标题</h1>\n<p data-source-units="1">有两组。</p>\n<p data-source-units="2">另一项。</p>'
)
PATCH = dict(line=2, refs=[3], why="结论对应第三句", old="两组", new="三组")


def writer(tmp_path, answers, **kw):
    return session(
        tmp_path, answers, terms=True, indexed=indexed_material(T), shared=shared_material(T), **kw
    )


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
    assert (s.output / "before-check.txt").read_bytes() == (s.output / "draft.txt").read_bytes()


@pytest.mark.parametrize("reply,status", [("[]", "kept"), ("junk", "fallback:original")])
def test_confirm_or_fail_without_rewrite(tmp_path, reply, status):
    s, _ = writer(tmp_path, [act("submit", DRAFT, check=[1]), reply])
    s.run(T)
    assert s.stages[-1]["status"] == status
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


def test_codex_drawing_and_check_can_overlap_without_mixing_artifacts(tmp_path):
    s, _ = writer(tmp_path, [], budget=3)
    s.provider = config.CODEX
    sync = threading.Barrier(2, timeout=5)

    def respond(model, effort, prompt, media, limit):
        if "当前任务是选择下一步" in prompt:
            text = act("submit", DRAFT + "\n" + FIG, check=[1])
        else:
            sync.wait()
            if "你在核对" in prompt:
                assert "流程说明" not in prompt and "另一项" not in prompt
                text = json.dumps([PATCH])
            else:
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
