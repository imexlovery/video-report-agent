import json

import pytest
from next_fixtures import change

from video_report_agent.report_runtime import config, models


def test_subscription_levels(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    model = "gpt-6-luna"
    change(config.CODEX, model, efforts=["high", "max"], effort="high", stage_efforts={})
    cache = tmp_path / "models_cache.json"
    cache.write_text(
        json.dumps({"models": [{"slug": model, "supported_reasoning_levels": [{"effort": "low"}]}]})
    )
    assert config.levels(config.CODEX, model) == ("high", "max")
    assert config.selection(model, provider=config.CODEX)["thinking"] == "high"
    with pytest.raises(ValueError):
        config.selection(model, "low", provider=config.CODEX)
    cache.write_text("{")
    assert config.levels(config.CODEX, model) == ("high", "max")


@pytest.mark.parametrize(
    "provider", [config.CHAT, config.RESPONSES, config.GEMINI, config.DEEPSEEK]
)
def test_provider_levels(provider):
    change(provider, "a", efforts=["light", "max"])
    change(provider, "b", efforts=[])
    assert config.levels(provider, "a") == ("default", "light", "max")
    assert config.levels(provider, "b") == ("default",)
    with pytest.raises(ValueError):
        config.selection("a", "medium", provider=provider)
    assert config.selection("a", "max", provider=provider)["thinking"] == "max"
    for efforts, reason in [(["a", "a"], "档位列表无效"), (["bad value"], "efforts")]:
        with pytest.raises(ValueError, match=reason):
            models.Profile(
                provider=provider,
                model="bad",
                base_url="https://test.invalid",
                efforts=efforts,
            )


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-terra"])
def test_configured_effort_range(model, monkeypatch, tmp_path):
    monkeypatch.setenv("VREPORT_CATALOG_PATH", str(tmp_path / "missing"))
    assert config.levels(config.CODEX, model) == ("low", "medium", "high", "xhigh", "max")
    assert config.selection(model, "max", provider=config.CODEX)["thinking"] == "max"


def test_backup_only_is_not_a_cli_primary():
    change(config.CODEX, "gpt-6-luna", backup_only=True)
    with pytest.raises(ValueError, match="备用"):
        models.named("codex-gpt-6-luna")


@pytest.mark.parametrize(
    "pricing",
    [
        {"input": -1, "output": 2},
        {"input": 0, "output": 1, "weekday_peak_utc": {"factor": -1, "hours": [[1, 2]]}},
        {"input": 1, "output": 2, "tiers": [{"tier": {"size": "unknown"}}]},
    ],
)
def test_invalid_pricing_never_reaches_worker(pricing):
    with pytest.raises(ValueError):
        models.Profile(provider=config.CODEX, model="demo", pricing=pricing)
