"""Explicit, synthetic Next records for offline tests."""

import json

from video_report_agent.report_runtime import models

ASTRA = "gpt-6.3-astra"
SOL = "gpt-6.2-sol"
URLS = {
    "openai-responses": "https://api.openai.com/v1",
    "openai-chat": "https://mock.invalid/gateway/v1",
    "deepseek": "https://api.deepseek.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}
KEYS = {
    "openai-responses": "OPENAI_API_KEY",
    "openai-chat": "MOCK_CHAT_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "gemini": "GEMINI_API_KEY",
}


def fixture_rows():
    rows = {}
    for provider in ("openai-responses", "openai-codex"):
        for model in (ASTRA, SOL, "gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol"):
            codex = provider == "openai-codex"
            alias = ("codex-" if codex else "") + model
            row = dict(
                provider=provider,
                model=model,
                effort="high" if model == SOL else "low",
                inputs=["text", "image"] + (["video", "audio"] if model == ASTRA else []),
                efforts=["low", "medium", "high", "xhigh", "max"],
                stage_efforts={"check": "low", "term-search": "low"},
                search_usd=0.01,
                explicit_cache=not codex,
                budgets={
                    "standard": 6000 if codex else 16000,
                    "style": 6000 if model == SOL else 2000,
                },
            )
            if not codex:
                row.update(base_url=URLS[provider], api_key_env=KEYS[provider])
            from video_report_agent.report_runtime import catalog

            row["pricing"] = catalog.info(provider, model)["usd_per_million"].copy()
            if model == ASTRA:
                row["pricing"]["cache_write_12h"] = 20
            rows[alias] = row
    for provider, names in {
        "openai-chat": [
            "example",
            "org/long-chat",
            "org/test",
            "custom",
            "other",
            "x",
            "test-model",
            "fixture",
            SOL,
            ASTRA,
            "primary",
            "backup",
            "unlisted",
            "any",
        ],
        "deepseek": ["deepseek-flash", "deepseek-v4-pro", "custom", SOL, "any"],
        "gemini": ["gemini-3.8-flash", "custom"],
        "openai-responses": ["custom", "any", "demo", "external", "unknown-text-model"],
    }.items():
        for model in names:
            alias = (
                provider + "-" if model in rows or model in ("any", "custom") else ""
            ) + model.replace("/", "-")
            row = dict(
                provider=provider, model=model, base_url=URLS[provider], api_key_env=KEYS[provider]
            )
            if provider in ("deepseek", "gemini"):
                from video_report_agent.report_runtime import catalog

                suggestion = catalog.info(provider, model)
                row["pricing"] = suggestion["usd_per_million"]
                row["inputs"] = [
                    x for x in suggestion["inputs"] if x in ("text", "image", "audio", "video")
                ]
            rows[alias] = row
    rows["custom"] = rows.pop("openai-chat-custom")
    return rows


def change(provider, model, **fields):
    path = models.path()
    rows = json.loads(path.read_text())
    alias = next(
        (k for k, v in rows.items() if v["provider"] == provider and v["model"] == model), None
    )
    if alias is None:
        alias = provider + "-" + model.replace("/", "-")
        rows[alias] = dict(
            provider=provider,
            model=model,
            base_url=URLS.get(provider, ""),
            api_key_env=KEYS.get(provider, ""),
        )
    rows[alias].update(fields)
    path.write_text(json.dumps(rows))
    return alias


def endpoint(provider, url):
    path = models.path()
    rows = json.loads(path.read_text())
    for row in rows.values():
        if row["provider"] == provider:
            row.update(base_url=url)
    path.write_text(json.dumps(rows))
