import json

import pytest
from next_fixtures import ASTRA

from video_report_agent.report_runtime import Session, api, media, plugins
from video_report_agent.report_runtime.plugins import select, verify

T = "[unit-000001 | 0.000–3.000s] 天青色"
D = '<h1>颜色</h1><p data-source-units="unit-000001">天青色</p>'


def run(tmp_path, replies, model=ASTRA, budget=3, **kwargs):
    def call(m, e, p, items, limit):
        return dict(
            model=m,
            status="completed",
            text=next(seq),
            usage=dict(input_tokens=9, input_tokens_details=dict(cached_tokens=3), output_tokens=1),
        )

    seq = iter(replies)
    s = Session(
        tmp_path / "a",
        call,
        model,
        "low",
        provider="openai-responses",
        max_calls=budget,
        native=kwargs.pop("native", False),
    )
    s.run(None if s.native else T, **kwargs)
    return s


def test_budget_reserves_writer(tmp_path):
    s = run(tmp_path, [D], budget=1, plugins=[select, verify])
    assert len(s.calls) == 1 and s.stages[0]["status"] == "skip:budget"
    with pytest.raises(FileExistsError):
        s.run(T)


@pytest.mark.parametrize("answer", ["{}", '["unit-000002"]', "bad"])
def test_untrusted_plan(tmp_path, answer):
    s = run(tmp_path, [answer, D], plugins=[select, verify])
    assert not s.windows and len(s.calls) == 2


def test_no_media(tmp_path):
    s = run(
        tmp_path,
        ['["unit-000001"]', D],
        model="unknown-text-model",
        video=tmp_path / "bad",
        plugins=[select, verify],
    )
    assert s.stages[-1]["status"] == "skip:capability"
    assert not s.source.observations


def test_av(tmp_path, monkeypatch):
    monkeypatch.setattr(plugins, "duration", lambda p: 3)
    monkeypatch.setattr(plugins, "clips", lambda *args: [])
    s = run(
        tmp_path,
        [
            '["unit-000001","unit-000001"]',
            '[["unit-000001","screen","蓝色"],["bad","audio","红色"]]',
            D,
        ],
        video=tmp_path / "test",
        plugins=[select, verify],
    )
    assert len(s.windows) == len(s.source.observations) == 1
    assert s.source.observations["av-1"].end_ms == 3000
    assert len(s.calls) == 3 and "蓝色" in (s.output / "request-3.txt").read_text()


def test_repair_once(tmp_path):
    s = run(tmp_path, ["bad", D], repair=True)
    assert [c["name"] for c in s.calls] == ["write", "repair"]
    assert (s.output / "report.html").exists()


def test_failure_persisted(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, ["bad", "bad", D], repair=True)
    r = json.loads((tmp_path / "a/receipt.json").read_text())
    assert (
        r["status"] == "failed"
        and len(r["calls"]) == 2
        and not (tmp_path / "a/report.html").exists()
    )


def test_direct_guard(tmp_path):
    with pytest.raises(ValueError, match="直读"):
        run(tmp_path, [D], native=True, model="gpt-6-luna", video=tmp_path / "v")


def test_native_agent_rejects_transcript_before_provider_call(tmp_path):
    def unexpected(*args):
        pytest.fail("mixed input must not reach provider")

    session = Session(tmp_path / "agent", unexpected, ASTRA, "low", provider="openai-responses",
                      native=True, strategy="agent")
    with pytest.raises(ValueError, match="直读不可混入转写"):
        session.run(T, video=tmp_path / "source.mp4")
    assert session.calls == []


def test_native(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "duration", lambda p: 250)
    monkeypatch.setattr(media, "clips", lambda *args: [{"type": "input_audio"}])
    s = run(
        tmp_path, [D], native=True, video=tmp_path / "test", plugins=[media.direct_video(40, 20)]
    )
    assert len(s.windows) == 3
    assert "天青色" not in (s.output / "request-1.txt").read_text()
    assert sum(x["end"] - x["start"] for x in s.windows) == 50


def test_incomplete_stream(monkeypatch):
    import httpx

    async def fake(client, request, **kw):
        return httpx.Response(200, request=request, text="data: [DONE]")

    monkeypatch.setattr(httpx.AsyncClient, "send", fake)
    with pytest.raises(ValueError, match="流未结束"):
        api.responses("test")(ASTRA, "low", "x", [], 1)


def test_inline_zero_padding_no_extra_call(tmp_path):
    bad = '<h1>颜色</h1><p>原句<span data-source-units="unit-01"></span></p>'
    s = run(tmp_path, [bad], repair=True)
    assert len(s.calls) == 1
    assert '<p data-source-units="unit-000001">原句</p>' in (s.output / "draft.txt").read_text()


def test_ambiguous_padding_and_unknown():
    from video_report_agent.next_report.evidence import Evidence
    from video_report_agent.report_runtime.normalize import normalize

    ev = Evidence(T + "\n[unit-01 | 3.000–4.000s] 另一条")
    raw = '<p data-source-units="unit-1 unit-9">正文</p>'
    assert normalize(raw, ev) == raw


def test_custom_backend_and_filter(tmp_path):
    def local(draft, source):
        return draft.replace("颜色", "标题")

    s = run(tmp_path, [D], model="external", filters=[local])
    assert "标题" in (s.output / "draft.txt").read_text()
    assert not json.loads((s.output / "receipt.json").read_text())["priced"]


def test_duplicate_plugin_no_request(tmp_path):
    with pytest.raises(ValueError, match="重复插件"):
        run(tmp_path, [], plugins=[select, select])


def test_generator_plugins_and_response_model(tmp_path):
    def call(*args):
        return dict(
            model="gpt-6-luna",
            usage=dict(
                input_tokens=10, input_tokens_details=dict(cached_tokens=0), output_tokens=10
            ),
            text=D,
            status="completed",
        )

    def marker(s):
        s.hints.append("test")

    s = Session(tmp_path / "test", call, ASTRA, "low", provider="openai-responses")
    s.run(T, plugins=iter([marker]))
    assert s.hints == ["test"]
    assert float(s.calls[0]["cost"]["total_usd"]) == 0.000006


def test_empty_track(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("requires FFmpeg")
    path = tmp_path / "short.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.1", path], check=True
    )
    assert media.extract(path, 0, 0.08)["type"] == "input_audio"
    with pytest.raises(subprocess.CalledProcessError):
        media.extract(path, 1, 1)


def test_reuse_verbatim_prefix(tmp_path):
    from video_report_agent.report_runtime import shared_material

    shared = shared_material(T)
    prompts = []

    def call(model, effort, prompt, media, limit):
        prompts.append(prompt)
        return dict(
            model=model,
            status="completed",
            text=D if len(prompts) > 1 else '["unit-000001"]',
            usage=dict(
                input_tokens=15, input_tokens_details=dict(cached_tokens=0), output_tokens=2
            ),
        )

    s = Session(tmp_path / "cached", call, ASTRA, "low", provider="openai-responses", shared=shared)
    s.run(T, plugins=[select])
    assert len(prompts) == 2
    for p in prompts:
        blocks = api.content_blocks(p, [], shared)
        assert blocks[0]["text"] == shared and "prompt_cache_breakpoint" in blocks[0]
        assert p.count(T) == 1 and "prompt_cache_breakpoint" not in blocks[1]
    assert "prompt_cache_breakpoint" not in api.content_blocks("media", [], shared)[0]
    with pytest.raises(ValueError, match="前缀"):
        Session(
            tmp_path / "other", call, ASTRA, "low", provider="openai-responses", shared=shared
        ).run(T + "变更")


def test_missing_usage_not_free(tmp_path):
    def call(*args):
        return dict(model=ASTRA, usage=None, status="completed", text=D)

    s = Session(tmp_path / "run", call, ASTRA, "low", provider="openai-responses")
    s.run(T)
    assert not json.loads((s.output / "receipt.json").read_text())["priced"]


def test_invalid_terms_retains_receipt(tmp_path, monkeypatch):
    import sys

    from video_report_agent.report_runtime.__main__ import main

    monkeypatch.setenv("VREPORT_PROVIDER", "openai-codex")
    f = tmp_path / "input"
    f.write_text("invalid")
    monkeypatch.setattr("video_report_agent.report_runtime.config.login", lambda: "test")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "test",
            "--terms",
            "--transcript",
            str(f),
            "--model",
            "codex-"+ASTRA,
            "--output",
            str(tmp_path / "out"),
        ],
    )
    with pytest.raises(ValueError):
        main()
    assert json.loads((tmp_path / "out/receipt.json").read_text())["status"] == "failed"
