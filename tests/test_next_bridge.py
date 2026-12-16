import pytest

from video_report_agent import pipeline, usage
from video_report_agent.report_runtime import config, providers
from video_report_agent.storage import Store

URL = "BV1qxn16yEvP"


def source():
    video = "bilibili-" + URL + "-p1"
    return dict(
        version=1,
        video_id=video,
        snapshot=dict(
            video_id=video,
            bvid=URL,
            cid=1,
            title="合成标题",
            description="<测试简介>",
            uploader="示例",
            attribution="Bilibili",
            duration_ms=3000,
            sources={
                "subtitle_track": dict(
                    status="READY",
                    count=1,
                    body=[{"from": 0, "to": 2, "content": "只在转写里出现的文字"}],
                )
            },
        ),
    )


def fake(key, **kwargs):

    def generate(model, effort, prompt, media, limit):
        assert model == "gpt-6.2-sol" and effort == "high"
        assert "只在转写里出现的文字" in prompt
        return dict(
            model=model,
            status="completed",
            text='<h1>合成标题</h1><p data-source-units="unit-000001">正文</p>',
            subscription=True,
            usage=dict(
                input_tokens=100,
                output_tokens=8,
                total_tokens=108,
                cached_input_tokens=50,
            ),
        )

    return generate


@pytest.mark.parametrize("hosted", [True, False])
def test_report_and_statistics(tmp_path, monkeypatch, hosted):
    monkeypatch.setenv("VREPORT_OPENAI_API_KEY", "canary-not-persisted")
    monkeypatch.setenv("VREPORT_PROVIDER", "openai-codex")
    monkeypatch.setenv("VREPORT_MODEL", "gpt-6.2-sol")
    monkeypatch.setattr(config, "login", lambda: "test")
    monkeypatch.setenv("VREPORT_THINKING", "high")
    monkeypatch.setattr(providers, "codex", fake(None))
    monkeypatch.setattr(pipeline, "PiRunner", lambda **kwargs: pytest.fail("Pi invoked"))
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        hosted=hosted,
        transcript_mode="auto",
        prepared_source=source(),
    )
    monkeypatch.setenv("VREPORT_MODEL", "gpt-6-luna")
    result = pipeline.generate(run, render_image=False)
    assert result["state"] == "RENDERED", result
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    page = store.html(run.name)
    assert "只在转写里出现的文字" not in page and "对照原文" not in page
    assert "正文" in page and "&lt;测试简介&gt;" in page
    assert not (run / "pi.events.jsonl").exists()
    assert "next/receipt.json" in store.documents(run.name)
    stats = usage.execution_statistics(run, result)
    assert stats["models"] == ["gpt-6.2-sol"]
    assert stats["tokens"] == 108 and stats["llm_calls"] == 1
    assert stats["llm_usd_estimate"] is None
    assert stats["model_calls"][0]["message"]["provider"] == "openai-codex"
    assert usage.cached_call_costs(run, result, None)["tokens"] == 108
    assert all(b"canary-not-persisted" not in f.read_bytes() for f in run.rglob("*") if f.is_file())


def test_no_credential_fallback(monkeypatch):
    monkeypatch.setenv("VREPORT_PROVIDER", "openai-codex")
    monkeypatch.setenv("PI_API_KEY", "not-openai")
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-use")
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ValueError):
        config.credential()
    monkeypatch.setenv("PI_PROVIDER", "deepseek")
    monkeypatch.setenv("PI_MODEL", "deepseek-flash")
    monkeypatch.delenv("VREPORT_MODEL", raising=False)
    assert config.selection()["model"] == "gpt-6.2-sol"
    with pytest.raises(ValueError):
        config.selection(provider="custom")
    with pytest.raises(ValueError):
        config.settings(public=True, verify=True)


def test_request_error(tmp_path, monkeypatch):
    monkeypatch.setenv("VREPORT_OPENAI_API_KEY", "demo")
    monkeypatch.setenv("VREPORT_PROVIDER", "openai-codex")
    monkeypatch.setenv("VREPORT_MODEL", "gpt-6.2-sol")
    monkeypatch.setattr(config, "login", lambda: "test")

    def raise_error(*args, **kwargs):
        raise ValueError("invalid response")

    monkeypatch.setattr(providers, "codex", raise_error)
    run = pipeline.create_run(
        tmp_path, URL, runtime_name="next", transcript_mode="auto", prepared_source=source()
    )
    result = pipeline.generate(run, render_image=False)
    assert result["state"] == "FAILED"
    assert result["error_category"] == "EXTERNAL_MODEL_FAILURE"
    assert usage.call_costs(run, result, None)["llm_unpriced_calls"] == 1
    assert not (run / "report.html").exists()


def test_url_copy_edit_persists_both_versions(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("VREPORT_PROVIDER", config.CODEX)
    monkeypatch.setenv("VREPORT_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("VREPORT_THINKING", "high")
    monkeypatch.setattr(config, "login", lambda: "test")

    def respond(model, effort, prompt, media, limit):
        if "你是独立中文校订" not in prompt:
            return fake(None)(model, effort, prompt, media, limit)
        assert "只在转写里出现的文字" not in prompt
        key = next(iter(json.loads(prompt.splitlines()[-1])))
        return dict(
            model=model,
            text=json.dumps([[key, "正文", "修订稿"]]),
            status="completed",
            subscription=True,
            usage=dict(input_tokens=50, output_tokens=12),
        )

    monkeypatch.setattr(providers, "codex", respond)
    run = pipeline.create_run(
        tmp_path,
        URL,
        runtime_name="next",
        transcript_mode="auto",
        next_style_edit=True,
        prepared_source=source(),
    )
    status = pipeline.generate(run, render_image=False)
    assert status["state"] == "RENDERED", status
    assert status["style_edit"]["status"] == "applied"
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    docs = store.documents(run.name)
    assert "正文" in docs["next/draft.txt"]
    assert "修订稿" in docs["next/final.txt"] and "修订稿" in store.html(run.name)
    assert usage.execution_statistics(run, status)["llm_calls"] == 2
