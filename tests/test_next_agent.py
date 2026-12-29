"""Exercise alternate decisions with real parsing, rendering, storage and mock transports."""

import json
from pathlib import Path

import pytest
from next_fixtures import ASTRA
from test_runtime import D, T

from video_report_agent.report_runtime import Session, config, media, shared_material

U = "unit-000001"
V = "unit-000002"
TEXT = T + "\n[unit-000002 | 10.000–15.000s] 青蓝色"
DRAFT = D.replace("</h1>", "</h1>\n")
FRAME = dict(type="input_image", image_url="test")
CLIP = dict(type="input_audio", audio_url="test")


def act(name, body="", **params):
    return json.dumps(dict(action=name, **params), ensure_ascii=False) + "\n" + body


def session(tmp_path, answers, *, model=ASTRA, budget=4, subscription=False, **kw):
    calls = []
    seq = iter(answers)

    def respond(model, effort, prompt, parts, limit):
        calls.append((prompt, parts))
        reply = next(seq)
        text = reply(prompt, parts) if callable(reply) else reply
        return dict(
            model=model,
            text=text,
            status="completed",
            subscription=subscription,
            usage=dict(input_tokens=20, output_tokens=4, cached_input_tokens=10),
        )

    return Session(
        tmp_path / "run",
        respond,
        model,
        "low",
        provider=config.RESPONSES,
        max_calls=budget,
        strategy="agent",
        **kw,
    ), calls


@pytest.fixture
def movie(monkeypatch):
    monkeypatch.setattr(media, "duration", lambda _: 260)
    monkeypatch.setattr(media, "clips", lambda path, windows: [CLIP for w in windows])
    monkeypatch.setattr(media, "frames", lambda path, windows: [FRAME for w in windows])
    return Path("never-pass-this-path.mp4")


def test_no_mandatory_steps(tmp_path, movie):
    s, calls = session(tmp_path, [D], terms=True, verify=True)
    s.run(TEXT, video=movie)
    assert len(calls) == 1 and not calls[0][1]
    assert '"guides"' not in calls[0][0] and "沿用原片讲述和展示的顺序" not in calls[0][0]
    assert s.stages[0]["status"] == "submitted" and not s.windows
    assert (s.output / "draft.txt").read_text() == D


def test_defer_decision_until_observation(tmp_path, movie):
    def decide(prompt, parts):
        assert parts == [FRAME] and "av-1" in prompt
        return act(
            "clip",
            units=[V],
            observations=[dict(id="av-1", channel="subtitle", text="画面模糊", status="uncertain")],
        )

    def finish(prompt, parts):
        assert parts == [CLIP] and "画面模糊" in prompt
        return act(
            "submit",
            D.replace(U, V + '" data-source-evidence="av-2'),
            observations=[dict(id="av-2", channel="audio", text="青蓝色")],
        )

    s, calls = session(
        tmp_path,
        [act("frames", units=[U]), decide, finish],
        verify=True,
        shared=shared_material(TEXT),
    )
    article = s.run(TEXT, video=movie)
    assert [a["name"] for a in s.stages] == ["frames", "clip", "submit"]
    assert [w["id"] for w in s.windows] == [U, V]
    assert article.references == [[V, "av-2"]]
    assert all(
        p.startswith(s.shared) and p.count(TEXT) == 1 and str(movie) not in p for p, _ in calls
    )
    assert len(json.loads((s.output / "observations.json").read_text())) == 2


@pytest.mark.parametrize("native", [True, False])
def test_review_then_check_media_and_submit_edit(tmp_path, movie, native):
    replies = [act("clip", units=[U])] if native else []
    replies += [
        act("save", DRAFT),
        act("review"),
        act("frames", units=[V], at=185 if native else 12),
        act("edit", f'<p data-source-units="{V}">改写</p>', start=2, end=2, submit=True),
    ]
    s, calls = session(tmp_path, replies, native=native, verify=not native, budget=6)
    s.run(None if native else TEXT, video=movie)
    assert "第1处 unit-000001" in calls[-2][0]
    assert calls[-1][1] == [FRAME]
    assert (s.output / f"draft-{2 if native else 1}.txt").read_text() == DRAFT
    assert (s.output / "draft.txt").read_text() == DRAFT.replace(U, V).replace("天青色", "改写")
    assert s.stages[-1]["submit"] and s.stages[-1]["status"] == "submitted"


def test_invalid_edit_keeps_saved_draft(tmp_path):
    s, calls = session(
        tmp_path,
        [act("save", DRAFT), act("edit", "<script>bad</script>", start=2, end=2), act("submit")],
    )
    s.run(T)
    assert "不支持" in calls[-1][0]
    assert s.stages[1]["status"] == "rejected"
    assert (s.output / "draft.txt").read_text() == DRAFT


def test_find_and_revise_after_local_validation(tmp_path):
    s, calls = session(tmp_path, [act("find", query="青蓝"), D.replace(U, V + "3"), D], terms=True)
    s.run(TEXT)
    assert "匹配及邻文" in calls[1][0] and "找不到引用" in calls[2][0]
    assert [r["name"] for r in s.stages] == ["find", "submit", "submit"]
    assert len(s.calls) == 3


@pytest.mark.parametrize(
    "request_text",
    [
        act("clip", units=[U]),
        act("frames", units=[U]),
        act("find", query="青蓝"),
        act("bash", cmd="never"),
        act("submit", D, observations=[dict(id="av-1", channel="audio", text="捏造")]),
        act("submit", D, path="/tmp/x"),
        "[]",
    ],
)
def test_scope_is_not_derived_from_model_or_video_presence(tmp_path, movie, request_text):
    s, calls = session(tmp_path, [request_text, D])
    s.run(TEXT, video=movie)
    assert not s.source.observations and not s.windows
    assert s.stages[0]["status"] == "rejected"
    assert all(
        not parts and '"action":"clip"' not in p and '"action":"frames"' not in p
        for p, parts in calls
    )


def test_image_only_cannot_claim_audio_or_change_anchors(tmp_path, movie):
    s, calls = session(
        tmp_path,
        [
            act("clip", units=[U]),
            act("frames", units=[U]),
            act("submit", D, observations=[dict(id="av-1", channel="audio", text="假声音")]),
            D,
        ],
        model="gpt-6.2-sol",
        verify=True,
    )
    s.run(TEXT, video=movie)
    assert all("clip" not in p for p, _ in calls)
    assert [c[1] for c in calls] == [[], [], [FRAME], []]
    assert s.source.observations["av-1"].channel == "media"
    assert "假声音" not in (s.output / "observations.json").read_text()


def test_window_bound_and_dedup(tmp_path, movie):
    s, calls = session(
        tmp_path,
        [
            act("frames", units=[U, V]),
            act("frames", units=[U]),
            act("clip", units=[V, U]),
            act("frames", units=[V], at=11),
            D,
        ],
        verify=True,
        budget=5,
    )
    s.run(TEXT, video=movie)
    assert len(s.windows) == 4
    assert [bool(c[1]) for c in calls] == [False, True, False, True, False]
    assert [a["status"] for a in s.stages] == ["ok", "rejected", "ok", "rejected", "submitted"]


def test_no_implicit_submission_or_call_beyond_budget(tmp_path, movie):
    s, calls = session(tmp_path, [act("save", D), act("clip", units=[U])], verify=True, budget=2)
    with pytest.raises(ValueError, match="无法提交"):
        s.run(TEXT, video=movie)
    assert len(calls) == 2 and not s.windows
    assert not (s.output / "report.html").exists()
    receipt = json.loads((s.output / "receipt.json").read_text())
    assert receipt["status"] == "failed" and len(receipt["calls"]) == 2


def test_two_turn_choice_is_explicit(tmp_path):
    s, calls = session(tmp_path, [act("review", DRAFT), act("submit")], budget=2)
    s.run(TEXT)
    assert "本轮就要提交含图稿" in calls[0][0] and "校样" not in calls[0][0]
    assert "稿中尚无独立图" not in calls[1][0]


@pytest.mark.parametrize("observed", [True, False])
def test_only_offer_native_figures_with_local_evidence(tmp_path, movie, observed):
    readings = [dict(id="av-1", channel="screen", text="现场画面")] if observed else []
    s, calls = session(
        tmp_path,
        [act("clip", units=[U]), act("review", DRAFT, observations=readings), act("submit")],
        native=True,
    )
    s.run(None, video=movie)
    assert "原生图示需" in calls[1][0]
    assert ("稿中尚无独立图" in calls[2][0]) is observed
    assert ("图示选题" in calls[2][0]) is observed
    assert len(s.calls) == 3


def test_native_batch_and_focus_stay_in_sample(tmp_path, movie):
    s, calls = session(
        tmp_path,
        [
            act("clip", units=[V, U]),
            act("frames", units=[V], at=146),
            act("clip", units=[V], at=138),
            D,
        ],
        native=True,
    )
    (tmp_path / "transcript.md").write_text(TEXT)
    s.run(None, video=movie, sample_seconds=20)
    assert [parts for _, parts in calls] == [[], [CLIP, CLIP], [], [CLIP]]
    assert s.windows[-1]["start"] == 133 and s.windows[-1]["end"] == 140
    assert all("天青色" not in p and str(movie) not in p for p, _ in calls)
    assert len(s.segments) == 3 and len(s.windows) == 3


def test_native_rejects_unread_and_mismatched_sources(tmp_path, movie):
    s, calls = session(
        tmp_path,
        [
            D,
            act("clip", units=[V]),
            act(
                "submit",
                D.replace(U, U + " " + V + '" data-source-evidence="av-1'),
                observations=[dict(id="av-1", channel="audio", text="直接观察")],
            ),
            D.replace(U, V),
        ],
        native=True,
    )
    s.run(None, video=movie)
    assert "尚未读取" in calls[1][0] and "尚未读取" in calls[3][0]
    assert s.stages[-1]["status"] == "submitted"


def test_native_single_turn_receives_media(tmp_path, movie):
    s, calls = session(tmp_path, [D], native=True, budget=1)
    s.run(None, video=movie)
    assert calls[0][1] == [CLIP, CLIP]


def test_strategy_is_strict(monkeypatch):
    monkeypatch.setenv("VREPORT_NEXT_STRATEGY", "agentic")
    with pytest.raises(ValueError, match="VREPORT_NEXT_STRATEGY"):
        config.settings()


def test_can_cite_supplied_clip_without_inventing_a_description(tmp_path, movie):
    s, calls = session(
        tmp_path,
        [act("clip", units=[U]), D.replace(U, U + '" data-source-evidence="av-1')],
        native=True,
    )
    s.run(None, video=movie)
    receipt = s.source.observations["av-1"]
    assert receipt.channel == "media" and "未单独记录内容" in receipt.text
    assert "取材记录" not in (s.output / "report.html").read_text()
    assert len(calls) == 2


def test_rejected_action_keeps_receipt_and_allows_explicit_replay(tmp_path, movie):
    s, calls = session(
        tmp_path,
        [
            act("clip", units=[U]),
            "bad",
            act("replay"),
            act(
                "submit",
                D.replace(U, U + '" data-source-evidence="av-1'),
                observations=[dict(id="av-1", channel="audio", text="听清了")],
            ),
        ],
        native=True,
    )
    s.run(None, video=movie)
    assert [parts for _, parts in calls] == [[], [CLIP], [], [CLIP]]
    assert "未单独记录内容" in calls[2][0] and "replay" in calls[2][0]
    assert "replay" not in calls[3][0]
    assert len(s.windows) == 1 and s.windows[0]["replayed"]
    assert s.source.observations["av-1"].text == "听清了"


def test_user_images_can_be_reopened_without_video(tmp_path):
    picture = tmp_path / "shot.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\nsample")
    s, calls = session(tmp_path, [act("find", query="青"), act("images"), D], terms=True)
    s.run(TEXT, images=[picture])
    assert calls[0][1] == calls[2][1] and calls[2][1][0]["type"] == "input_image"
    assert calls[1][1] == [] and "附图仅作辅助" not in calls[1][0]


def test_native_subframe_tail_is_not_offered_as_a_video(tmp_path, movie, monkeypatch):
    monkeypatch.setattr(media, "duration", lambda _: 180.05)
    s, calls = session(tmp_path, [act("clip", units=[U]), D], native=True)
    s.run(None, video=movie)
    assert len(s.segments) == 1 and V not in calls[0][0]
    assert s.segments[0]["end"] == 180.05


@pytest.mark.parametrize(
    ("duration", "count"), [(1592, 6), (2451, 9), (3601, 7), (5719.85, 10), (6000, 10)]
)
def test_subscription_long_native_preserves_whole_sound(
    tmp_path, movie, monkeypatch, duration, count
):
    monkeypatch.setattr(media, "duration", lambda _: duration)
    s, calls = session(tmp_path, [D], native=True, budget=1, subscription=True)
    s.provider = config.CODEX
    s.run(None, video=movie)
    assert len(s.windows) == count and len(calls[0][1]) == count
    assert s.windows[0]["start"] == 0 and s.windows[-1]["end"] == duration
    assert all(a["end"] == b["start"] for a, b in zip(s.windows, s.windows[1:]))
    assert sum(len(w["frames"]) for w in s.windows) <= 100


@pytest.mark.parametrize(("provider", "duration"), [(config.RESPONSES, 1201), (config.CODEX, 6001)])
def test_long_native_stays_within_selected_transport(
    tmp_path, movie, monkeypatch, provider, duration
):
    monkeypatch.setattr(media, "duration", lambda _: duration)
    s, calls = session(tmp_path, [], native=True, budget=1)
    s.provider = provider
    with pytest.raises(ValueError, match="超限"):
        s.run(None, video=movie)
    assert not calls


def test_screen_text_has_no_pixel_or_audio_authority(tmp_path, movie, monkeypatch):
    from video_report_agent.report_runtime import indexed_material

    seen = []

    def ocr(video, windows):
        seen.extend(windows)
        return [(V, 12.5, "示例读数 38/77")]

    monkeypatch.setattr(media, "screen_text", ocr)
    s, calls = session(
        tmp_path,
        [act("ocr", units=["2"]), act("ocr", units=["2"]), D],
        screen_ocr=True,
        shared=shared_material(TEXT),
        indexed=indexed_material(TEXT),
    )
    s.supports_images = s.supports_native = False
    s.run(TEXT, video=movie)
    assert all(not parts for _, parts in calls)
    assert '"action":"ocr"' in calls[0][0] and '"action":"frames"' not in calls[0][0]
    assert "[2] 12.50s 示例读数 38/77" in calls[1][0]
    assert len(seen) == 1 and seen[0]["frames"] == [12.5, 11, 14]
    assert "未核对过" in calls[2][0]
    assert s.source.transcript == TEXT


def test_ocr_optional_failure_and_permissions(tmp_path, movie, monkeypatch):
    def fail(*a):
        raise RuntimeError("private local detail")

    monkeypatch.setattr(media, "screen_text", fail)
    s, calls = session(tmp_path, [act("ocr", units=[U]), D], screen_ocr=True)
    s.run(TEXT, video=movie)
    assert "OCR 失败" in calls[-1][0] and "private local" not in calls[-1][0]
    assert '"action":"ocr"' not in calls[-1][0]
    s, calls = session(tmp_path / "off", [act("ocr", units=[U]), D])
    s.run(TEXT)
    assert "工具未开放" in calls[-1][0]
    s, _ = session(tmp_path / "mix", [], screen_ocr=True, verify=True)
    with pytest.raises(ValueError, match="屏幕文字"):
        s.run(TEXT, video=movie)



@pytest.mark.parametrize("init", [True, False])
def test_screen_ocr_provider_error_stays_local(init, tmp_path, movie, monkeypatch):
    from video_report_agent import transcript_foundation

    class ProviderError(Exception):
        pass

    class Broken:
        def __init__(self):
            if init:
                raise ProviderError("private backend details")

        def recognize(self, image):
            raise ProviderError("private backend details")

    monkeypatch.setattr(transcript_foundation, "RapidOcrBackend", Broken)
    monkeypatch.setattr(media.subprocess, "run", lambda *a, **kw: None)
    s, calls = session(tmp_path, [act("ocr", units=[U]), D], screen_ocr=True)
    s.run(TEXT, video=movie)
    assert "OCR 失败" in calls[1][0] and "private backend" not in calls[1][0]
    assert not calls[1][1]



def test_ocr_keeps_earlier_evidence_until_submit(tmp_path, movie, monkeypatch):
    def recognize(video, windows):
        uid = windows[0]["id"]
        return [(uid, windows[0]["center"], "原片甲" if uid == U else "原片乙")]

    monkeypatch.setattr(media, "screen_text", recognize)
    s, calls = session(tmp_path, [act("ocr", units=[U]), act("ocr", units=[V]), D], screen_ocr=True)
    s.hosted = True
    s.run(TEXT, video=movie)
    assert "原片甲" in calls[-1][0] and "原片乙" in calls[-1][0]
    assert "原片甲" not in (s.output / "receipt.json").read_text()
    assert "原片乙" not in (s.output / "run.trace.jsonl").read_text()



def test_crowded_slide_keeps_large_type_and_units_without_cutting_them():
    from video_report_agent.transcript_foundation import OcrDetection

    def box(text, height, confidence=1):
        return OcrDetection(text, confidence, ((0, 0), (200, height)))

    hits = [box("小字背景" * 3, 8), box("每次", 21), box("42", 90), box("不确定", 100, 0.1)]
    seen = set()
    assert media._screen_excerpt(hits, seen, limit=12) == "每次 · 42"
    assert media._screen_excerpt(hits, seen, limit=12) == "小字背景" * 3
    assert media._screen_excerpt(hits, seen) == ""


def test_ocr_index_records_canonical_ids(tmp_path, movie, monkeypatch):
    from video_report_agent.report_runtime import indexed_material

    monkeypatch.setattr(media, "screen_text", lambda *args: [(V, 12, "示例")])
    s, _ = session(tmp_path, [act("ocr", units=["2"]), D], screen_ocr=True,
                   indexed=indexed_material(TEXT), shared=shared_material(TEXT))
    s.run(TEXT, video=movie)
    assert s.stages[0]["units"] == [V]
    assert s.windows[0]["id"] == V
