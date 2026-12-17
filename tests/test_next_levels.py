import json

import pytest

from video_report_agent.report_runtime import config


def test_subscription_levels(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    model = "gpt-6-luna"
    cache = tmp_path / "models_cache.json"
    cache.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": model,
                        "supported_reasoning_levels": [{"effort": "high"}, {"effort": "max"}],
                    }
                ]
            }
        )
    )
    assert config.levels(config.CODEX, model) == ("high", "max")
    assert config.selection(model, provider=config.CODEX, defaults=False)["thinking"] == "high"
    with pytest.raises(ValueError):
        config.selection(model, "medium", provider=config.CODEX)
    cache.write_text("{")
    monkeypatch.setattr(config, "info", lambda p, m: dict(efforts=["none", "low", "xhigh", "max"]))
    assert config.levels(config.CODEX, model) == ("low", "xhigh", "max")


@pytest.mark.parametrize(
    "provider", [config.CHAT, config.RESPONSES, config.GEMINI, config.DEEPSEEK]
)
def test_provider_levels(provider, monkeypatch):
    monkeypatch.setattr(
        config,
        "info",
        lambda p, m: dict(
            efforts=["light", "max", "max", "bad value"] if m == "a" else [], reasoning=m == "a"
        ),
    )
    assert config.levels(provider, "a") == (
        "default",
        *(["none"] if provider == config.DEEPSEEK else []),
        "light",
        "max",
    )
    assert config.levels(provider, "b") == ("default",)
    with pytest.raises(ValueError):
        config.selection("a", "medium", provider=provider)
    assert config.selection("a", "max", provider=provider)["thinking"] == "max"


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-terra"])
def test_bundled_effort_range(model, monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("VREPORT_CATALOG_PATH", str(tmp_path / "missing"))
    assert config.levels(config.CODEX, model) == ("low", "medium", "high", "xhigh", "max")
    assert config.selection(model, "max", provider=config.CODEX)["thinking"] == "max"
