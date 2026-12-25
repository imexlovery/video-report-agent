import base64
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from test_runtime import D, T

from video_report_agent.report_runtime import (
    Session,
    build_session,
    catalog,
    config,
    media,
    plugins,
    price,
)
from video_report_agent.report_runtime.__main__ import main


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith("VREPORT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("VREPORT_CATALOG_PATH", str(tmp_path / "prices.gz"))
    for name in ("GEMINI_API_KEY", "VREPORT_CHAT_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.setenv(name, "mock-" + name)
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("no remote calls"))


def test_exact_match_and_no_cross_provider(monkeypatch):
    assert config.image_capable("deepseek", "deepseek-flash")
    assert not config.image_capable("deepseek", "deepseek-v4-pro")
    assert config.native_capable("gemini", "gemini-3.8-flash")
    assert not config.native_capable("openai-responses", "gpt-6-luna")
    assert config.image_capable("openai-codex", "gpt-6-luna")
    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", "https://example.invalid/v1")
    assert not catalog.info(config.CHAT, "gpt-6.3-astra")["matched"]
    monkeypatch.setenv("VREPORT_CHAT_IMAGE_MODELS", "test-model")
    assert config.image_capable(config.CHAT, "test-model")
    assert not catalog.info(config.CHAT, "test-model")["usd_per_million"]
    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", "https://openrouter.ai/api/v1/chat/completions")
    assert catalog.namespace(config.CHAT) == "openrouter"
    assert config.image_capable(config.CHAT, "openai/gpt-6.3-astra")


def test_offline_description(capsys):
    main(["--describe", "--provider", "deepseek"])
    result = json.loads(capsys.readouterr().out)
    assert result["matched"] and "image" in result["inputs"] and not result["native_video"]
    assert result["usd_per_million"]["input"] > 0


def test_atomic_refresh(monkeypatch):
    def fetch(url, **kwargs):
        assert url == catalog.URL and not kwargs.get("headers")
        m = {"modalities": {"input": ["text", "image"], "output": ["text"]}}
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={k: {"models": {"mock": m}} for k in ("google", "openai", "deepseek")},
        )

    monkeypatch.setattr(httpx, "get", fetch)
    assert catalog.refresh()["models"] == 3
    assert config.image_capable("deepseek", "mock")
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kw: httpx.Response(200, request=httpx.Request("GET", url), json={}),
    )
    with pytest.raises(ValueError):
        catalog.refresh()
    assert config.image_capable("deepseek", "mock")
    catalog.cache_path().write_bytes(b"broken")
    assert config.image_capable("deepseek", "deepseek-flash")


def test_weekend_and_peak():
    p = catalog.info("deepseek", "deepseek-flash")
    raw = dict(input_tokens=1000, output_tokens=100, cached_input_tokens=500)

    def at(day):
        return datetime(2026, 12, day, 2, tzinfo=timezone.utc).timestamp()

    assert price.price(p, raw, at(14))["total_usd"] == Decimal("0.000273")
    assert price.price(p, raw, at(13))["total_usd"] == Decimal("0.0001365")
    assert price.price(p, dict(input_tokens=10, output_tokens=2), at(14)) is None


@pytest.mark.parametrize(
    "provider,model", [(config.DEEPSEEK, "deepseek-flash"), (config.CHAT, "test-model")]
)
def test_real_chat_shape_with_mock_endpoint(tmp_path, monkeypatch, provider, model):
    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", "https://mock.invalid/v1")
    monkeypatch.setenv("VREPORT_CHAT_IMAGE_MODELS", "test-model")

    def send(client, request, **kw):
        message = json.loads(request.content)["messages"][0]["content"]
        assert message[0]["type"] == "text" and message[1]["type"] == "image_url"
        assert message[1]["image_url"]["url"].startswith("data:image/png;base64,")
        return httpx.Response(
            200,
            request=request,
            json=dict(choices=[dict(message=dict(content=D), finish_reason="stop")]),
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    path = tmp_path / "a.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    run = build_session(tmp_path / "out", config.selection(model, provider=provider))
    assert run.run(T, images=[path]).bindings == 1


def test_no_audio_for_images(tmp_path, monkeypatch):
    monkeypatch.setattr(plugins, "duration", lambda v: 5)

    def grab(v, t, *args):
        assert not args
        return dict(type="input_image", image_url="data:image/jpeg;base64,AA==")

    monkeypatch.setattr(media, "extract", grab)
    answers = iter(
        ['["unit-000001"]', '[["unit-000001","audio","虚构"],["unit-000001","screen","蓝色"]]', D]
    )

    def backend(*args):
        return dict(status="completed", model="deepseek-flash", text=next(answers))

    s = Session(tmp_path / "out", backend, "deepseek-flash", "default", provider=config.DEEPSEEK)
    s.run(T, video=tmp_path / "file", plugins=[plugins.select, plugins.verify])
    assert [o.channel for o in s.source.observations.values()] == ["screen"]


def test_gemini_mp4_inline_and_usage(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg unavailable")
    v = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=160x90:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            v,
        ],
        check=True,
    )

    def post(url, **kw):
        assert "gemini-3.8-flash:generateContent" in url
        assert kw["headers"] == {"x-goog-api-key": "mock-GEMINI_API_KEY"}
        parts = kw["json"]["contents"][0]["parts"]
        assert "天青色" not in parts[0]["text"]
        assert parts[-1]["inlineData"]["mimeType"] == "video/mp4"
        assert b"ftyp" in base64.b64decode(parts[-1]["inlineData"]["data"])[:20]
        assert parts[-1]["videoMetadata"]["fps"] > 0
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "candidates": [
                    dict(
                        finishReason="STOP",
                        content=dict(parts=[dict(thought=True, text="hidden"), dict(text=D)]),
                    )
                ],
                "usageMetadata": dict(
                    promptTokenCount=100,
                    candidatesTokenCount=20,
                    thoughtsTokenCount=5,
                    totalTokenCount=125,
                    promptTokensDetails=[dict(modality="AUDIO", tokenCount=30)],
                ),
            },
        )

    monkeypatch.setattr(httpx, "post", post)
    s = build_session(tmp_path / "out", config.selection(provider="gemini"), native=True)
    s.run(None, video=v, plugins=[media.direct_video()])
    assert s.calls[0]["usage"]["output_tokens"] == 25
    assert s.calls[0]["cost"]["total_usd"] == Decimal("0.00016875")
    assert (s.output / "draft.txt").read_text() == D


def test_discovery_never_switches_provider(monkeypatch):
    def get(url, **kw):
        assert url == "https://api.deepseek.com/models"
        assert kw["headers"]["Authorization"] == "Bearer mock-DEEPSEEK_API_KEY"
        return httpx.Response(
            200, request=httpx.Request("GET", url), json={"data": [{"id": "unknown"}]}
        )

    monkeypatch.setattr(httpx, "get", get)
    assert catalog.discover("deepseek") == ["unknown"]
    assert not catalog.info("deepseek", "unknown")["matched"]


def test_operator_rates_and_missing_counts(monkeypatch):
    monkeypatch.setenv("VREPORT_CHAT_RATES", '{"local/vendor": [1, 0.5, 3]}')
    entry = catalog.info(config.CHAT, "local/vendor")
    assert entry["rate_source"] == "operator"
    raw = dict(input_tokens=100, cached_input_tokens=20, output_tokens=10)
    assert price.price(entry, raw, 0)["total_usd"] == Decimal(".00012")
    monkeypatch.setenv("VREPORT_CHAT_RATES", '{"local/vendor": [1, -1, 3]}')
    with pytest.raises(ValueError):
        config.selection("local/vendor", provider=config.CHAT)


def test_startup_update_opt_in(monkeypatch):
    history = []
    monkeypatch.setattr(catalog, "refresh", lambda: history.append(1))
    catalog.refresh_if_due()
    assert not history
    monkeypatch.setenv("VREPORT_CATALOG_TTL_HOURS", "24")
    catalog.refresh_if_due()
    assert history == [1]
    catalog.cache_path().touch()
    catalog.refresh_if_due()
    assert history == [1]


def test_incomplete_chat_or_unknown_writes():
    from video_report_agent.report_runtime.chat import usage

    entry = catalog.info("deepseek", "deepseek-flash")
    for raw in [dict(total_tokens=119), dict(prompt_tokens_details={"cache_write_tokens": 30})]:
        counters = usage(
            dict(prompt_tokens=100, completion_tokens=10, prompt_cache_hit_tokens=0, **raw)
        )
        assert price.price(entry, counters, 0) is None
    entry = catalog.info("openai-responses", "gpt-5.4")
    u = dict(input_tokens=100, output_tokens=10, input_tokens_details=dict(cached_tokens=40))
    assert price.price(entry, u, 0)["total_usd"] == Decimal(".00031")


def test_frozen_media(monkeypatch, tmp_path):
    from video_report_agent import report_runtime

    monkeypatch.setattr(report_runtime, "native_capable", lambda *a: False)
    s = Session(tmp_path / "out", lambda *a: None, "gemini-3.8-flash", "default", provider="gemini")
    monkeypatch.setattr(report_runtime, "native_capable", lambda *a: True)
    assert s.supports_images and not s.supports_native


def test_reject_image_only_authorization_for_audio(tmp_path):
    from video_report_agent.pipeline import create_run

    with pytest.raises(ValueError, match="核查方式"):
        create_run(
            tmp_path,
            "BV1qxn16yEvP",
            runtime_name="next",
            transcript_mode="auto",
            visual_enhancement=True,
            evidence_mode="images",
            model_selection=config.selection(provider="gemini"),
        )


def test_catalog_reject_invalid_and_gemini_counts():
    from video_report_agent.report_runtime.gemini import usage

    raw = {
        k: {"models": {"fixture": {"modalities": {"input": None, "output": ["text"]}}}}
        for k in catalog.FIXED.values()
    }
    with pytest.raises(ValueError):
        catalog.validate(catalog.compact(raw))
    for detail in (None, [{"tokenCount": None}]):
        assert usage(dict(promptTokenCount=3, candidatesTokenCount=2, promptTokensDetails=detail))[
            "inconsistent"
        ]


def test_catalog_response_cache_writes():
    from video_report_agent.report_runtime.accounting import record_result

    record = {}
    usage = dict(
        input_tokens=100,
        output_tokens=10,
        input_tokens_details=dict(
            cached_tokens=30,
            cache_write_tokens=60,
            cache_write_tokens_details=dict(ttl_30m_tokens=60),
        ),
    )
    record_result(record, config.RESPONSES, dict(model=config.ASTRA, usage=usage))
    assert record["cost"]["total_usd"] == Decimal("0.001092")
    assert record["cost"]["source"] == "models.dev"
    usage["input_tokens_details"]["cache_write_tokens_details"] = dict(
        ttl_30m_tokens=50, ttl_12h_tokens=10
    )
    record_result(record, config.RESPONSES, dict(model=config.ASTRA, usage=usage))
    assert record["cost"]["total_usd"] == Decimal("0.001192")
    assert record["cost"]["source"] == "built-in"


def test_gateway_metadata_and_output_limit(monkeypatch):
    from video_report_agent.report_runtime import chat

    monkeypatch.setenv("VREPORT_CHAT_BASE_URL", "https://example.invalid/v1")
    row = dict(
        id="fixture",
        limit=dict(context=1000000, output=512),
        modalities=dict(input=["text", "image"]),
        reasoning=True,
        api_key="ignored",
        base_url="ignored",
        cost=dict(input=1, cache_read=0.5, output=3, cache_write=2, unit="USD/1M"),
    )

    def get(url, **kw):
        assert url == "https://example.invalid/v1/models"
        return httpx.Response(
            200, request=httpx.Request("GET", url), json={"data": [row, dict(id="other")]}
        )

    monkeypatch.setattr(httpx, "get", get)
    metadata = catalog.discover(config.CHAT, details_for="fixture")
    with pytest.raises(LookupError):
        catalog.discover(config.CHAT, details_for="missing")
    assert "ignored" not in metadata.model_dump_json()
    monkeypatch.setenv("VREPORT_CHAT_METADATA", json.dumps({"fixture": metadata.model_dump()}))
    entry = catalog.info(config.CHAT, "fixture")
    assert entry["context"] == 1000000 and entry["max_output"] == 512
    assert entry["reasoning"] and "image" in entry["inputs"]
    assert not catalog.info(config.CHAT, "other")["usd_per_million"]

    def send(client, request, **kw):
        assert json.loads(request.content)["max_tokens"] == 512
        return httpx.Response(200, request=request, json={"choices": []})

    monkeypatch.setattr(httpx.Client, "send", send)
    chat.chat("fake", config.chat_url())("fixture", "default", "test", [], 1200)
    usage = chat.usage(
        dict(
            prompt_tokens=100,
            completion_tokens=20,
            prompt_tokens_details=dict(cached_tokens=10, cache_write_tokens=5),
        )
    )
    result = price.price(entry, usage, 0)
    assert result["total_usd"] == Decimal("0.000160") and result["source"] == "gateway"
    assert result["cache_write"] == 5
    monkeypatch.setenv("VREPORT_CHAT_RATES", '{"fixture":[1,0,2,3]}')
    result = price.price(catalog.info(config.CHAT, "fixture"), usage, 0)
    assert result["total_usd"] == Decimal("0.00014") and result["source"] == "operator"


@pytest.mark.parametrize(
    "cost,expected",
    [
        (dict(input=0, output=0, cache_read=0, cache_write=0), 0),
        (dict(input=0, output=0), None),
        (dict(input=1, output=2, cache_read=1, cache_write=1), None),
        (dict(input=1, output=2, currency="CNY", unit="per_million_tokens"), None),
    ],
)
def test_gateway_units_and_unknown_usage(monkeypatch, cost, expected):
    from video_report_agent.report_runtime.accounting import record_result

    meta = catalog.GatewayMetadata.from_row(dict(cost=cost))
    monkeypatch.setenv("VREPORT_CHAT_METADATA", json.dumps({"fixture": meta.model_dump()}))
    for raw in [
        dict(input_tokens=1, output_tokens=2),
        dict(input_tokens=1, output_tokens=2, cached_input_tokens=0),
    ]:
        record = {}
        record_result(record, config.CHAT, dict(model="fixture", usage=raw))
        assert record.get("cost", {}).get("total_usd") == expected
    record = {}
    record_result(record, config.CHAT, dict(model="fixture", usage=None))
    assert "cost" not in record


def test_gateway_precedence_and_partial_cache(monkeypatch):
    from video_report_agent.report_runtime import chat

    meta = catalog.GatewayMetadata.from_row(
        dict(cost=dict(input=1, output=1, currency="CNY", unit="USD/1M"))
    )
    assert not meta.priced()
    monkeypatch.setattr(catalog, "namespace", lambda _: "example")
    monkeypatch.setattr(
        catalog,
        "database",
        lambda: dict(
            updated="fixture",
            providers={"example": {"models": {"fixture": {"efforts": ["low", "high"]}}}},
        ),
    )
    meta = catalog.GatewayMetadata(reasoning=False, cost=dict.fromkeys(catalog.RATE_KEYS, 0))
    monkeypatch.setenv("VREPORT_CHAT_METADATA", json.dumps({"fixture": meta.model_dump()}))
    assert config.levels(config.CHAT, "fixture") == ("default",)
    entry = catalog.info(config.CHAT, "fixture")
    usage = dict(
        prompt_tokens=20, completion_tokens=10, prompt_tokens_details=dict(cache_write_tokens=4)
    )
    assert price.price(entry, chat.usage(usage), 0)["total_usd"] == 0
    assert price.price(entry, chat.usage(dict(usage, prompt_cache_hit_tokens=21)), 0) is None
    usage["prompt_tokens_details"]["cache_write_tokens"] = 21
    assert price.price(entry, chat.usage(usage), 0) is None


@pytest.mark.parametrize("custom", [True, False])
def test_explicit_rates_do_not_borrow_missing_prices(monkeypatch, custom):
    from video_report_agent.report_runtime.accounting import record_result

    model = config.ASTRA
    monkeypatch.setenv(
        "VREPORT_MODEL_CONFIG", json.dumps({config.RESPONSES: {model: {"rates": [0, 0, 0]}}})
    )
    if custom:
        monkeypatch.setenv("VREPORT_RESPONSES_BASE_URL", "https://example.invalid/v1")
    usage = dict(
        input_tokens=100,
        output_tokens=10,
        input_tokens_details=dict(
            cached_tokens=30,
            cache_write_tokens=0 if custom else 60,
            cache_write_tokens_details=dict(ttl_30m_tokens=0 if custom else 60),
        ),
    )
    row = dict(name="term-search" if custom else "write")
    record_result(row, config.RESPONSES, dict(model=model, usage=usage, web_search_calls=1))
    assert "cost" not in row and row["pricing_status"] == "unknown"
