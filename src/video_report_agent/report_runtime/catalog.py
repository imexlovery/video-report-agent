"""Offline models.dev metadata. Catalog entries can never change credentials or URLs."""

import gzip
import json
import logging
import math
import os
import tempfile
import time
import zlib
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from . import models, scope

BUNDLE = Path(__file__).with_name("models-dev.json.gz")
URL = "https://models.dev/api.json"
FIXED = {p: v["catalog"] for p, v in models.PROTOCOLS.items() if "catalog" in v}


def validate(doc):
    try:
        providers = doc["providers"]
        if not isinstance(doc["updated"], str) or not all(
            providers[k]["models"] for k in FIXED.values()
        ):
            raise ValueError("目录不完整")
        for p in providers.values():
            if p.get("api") is not None and not isinstance(p["api"], str):
                raise ValueError("地址无效")
            for entry in p["models"].values():
                for field in ("inputs", "efforts"):
                    if not isinstance(entry[field], list) or not all(
                        isinstance(v, str) for v in entry[field]
                    ):
                        raise ValueError("输入能力或档位无效")
                rates = entry["cost"]
                if not isinstance(rates, dict) or any(
                    not valid_rate(rates[k])
                    for k in (
                        "input",
                        "output",
                        "cache_read",
                        "cache_write",
                        "input_audio",
                        "reasoning",
                    )
                    if k in rates
                ):
                    raise ValueError("目录费率无效")
    except (KeyError, AttributeError, TypeError, OverflowError) as exc:
        raise ValueError("目录格式无效") from exc
    return doc


def compact(raw):
    providers = {}
    for key, p in raw.items():
        records = {}
        for name, m in p.get("models", {}).items():
            modes = m.get("modalities", {})
            if "text" not in modes.get("output", []):
                continue
            records[name] = dict(
                inputs=modes.get("input", []),
                cost=m.get("cost", {}),
                context=m.get("limit", {}).get("context"),
                max_input=m.get("limit", {}).get("input"),
                max_output=m.get("limit", {}).get("output"),
                reasoning=m.get("reasoning"),
                efforts=next(
                    (
                        v["values"]
                        for v in m.get("reasoning_options", [])
                        if v["type"] == "effort" and "values" in v
                    ),
                    [],
                ),
                deprecated=m.get("status") == "deprecated",
            )
        if records:
            providers[key] = dict(api=p.get("api"), models=records)
    if not all(providers.get(k, {}).get("models") for k in set(FIXED.values())):
        raise ValueError("模型目录不完整")
    return dict(
        source=URL, updated=datetime.now(timezone.utc).date().isoformat(), providers=providers
    )


def cache_path():
    return Path(
        os.getenv("VREPORT_CATALOG_PATH") or Path.home() / ".cache/vreport/models-dev.json.gz"
    )


def refresh():
    """An explicit anonymous fetch; no traffic from normal reports."""
    response = httpx.get(URL, timeout=25, follow_redirects=False)
    response.raise_for_status()
    data = validate(compact(response.json()))
    path = cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(gzip.compress(json.dumps(data, separators=(",", ":")).encode(), mtime=0))
    Path(f.name).replace(path)
    return dict(
        updated=data["updated"],
        providers=len(data["providers"]),
        models=sum(len(p["models"]) for p in data["providers"].values()),
    )


@lru_cache(maxsize=2)
def _load(path, revision):
    with gzip.open(path, "rt") as f:
        return validate(json.load(f))


def database():
    for path in (cache_path(), BUNDLE):
        try:
            stat = path.stat()
            return _load(path, (stat.st_ino, stat.st_mtime_ns))
        except (OSError, ValueError, EOFError, zlib.error):
            continue
    raise ValueError("需要可用的 models.dev 目录")


def refresh_if_due():
    """Opt-in startup refresh; never consult a provider or send credentials."""
    hours = int(os.getenv("VREPORT_CATALOG_TTL_HOURS") or "0")
    if hours < 0:
        raise ValueError("目录刷新间隔不能为负数")
    if hours == 0:
        return
    try:
        path = cache_path()
        if not path.exists() or time.time() - path.stat().st_mtime >= hours * 3600:
            refresh()
    except (OSError, httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError):
        logging.getLogger(__name__).warning("模型目录更新失败，保留现有版本")


def namespace(provider):
    if provider in FIXED:
        protocol = models.PROTOCOLS[provider]
        if "url_env" in protocol:
            from .config import custom_endpoint

            if custom_endpoint(provider):
                return None
        return FIXED[provider]
    if provider != "openai-chat":
        return None
    explicit = scope.get("VREPORT_CHAT_CATALOG")
    providers = database()["providers"]
    if explicit:
        if explicit not in providers:
            raise ValueError("未知 VREPORT_CHAT_CATALOG")
        return explicit
    url = (
        scope.get("VREPORT_CHAT_BASE_URL", "").strip().rstrip("/").removesuffix("/chat/completions")
    )
    if not url:
        return None
    if url == models.PROTOCOLS["openai-responses"]["base_url"]:
        return "openai"
    matches = [k for k, p in providers.items() if (p.get("api") or "").rstrip("/") == url]
    return matches[0] if len(matches) == 1 else None


def entries(provider):
    return database()["providers"].get(namespace(provider), {}).get("models", {})


RATE_KEYS = ("input", "cache_read", "output", "cache_write")


class GatewayMetadata(BaseModel):
    """Only data fields, never transport settings from a remote model list."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    max_input: models.Tokens | None = None
    context: int | None = Field(default=None, gt=0, le=2**53 - 1)
    max_output: int | None = Field(default=None, gt=0, le=2**53 - 1)
    reasoning: bool | None = None
    image: bool | None = None
    cost: dict[Literal["input", "cache_read", "output", "cache_write"], float] = Field(
        default_factory=dict
    )
    usd_per_million: bool = False

    @classmethod
    def from_row(cls, row):
        limits = row.get("limit") or {}
        modes = (row.get("modalities") or {}).get("input")
        cost = row.get("cost") or {}
        rates = {k: cost[k] for k in RATE_KEYS if cost.get(k) is not None}
        if any(not valid_rate(v) for v in rates.values()):
            raise ValueError("无效网关价格")
        return cls(
            max_input=limits.get("input"),
            context=limits.get("context"),
            max_output=limits.get("output"),
            reasoning=row.get("reasoning"),
            image="image" in modes if isinstance(modes, list) else None,
            cost=rates,
            usd_per_million=(cost.get("unit") == "USD/1M" and cost.get("currency") in (None, "USD"))
            or (cost.get("currency") == "USD" and cost.get("unit") == "per_million_tokens"),
        )

    def priced(self):
        # Four explicit zeros have the same value in every currency and scale.
        if not all(valid_rate(v) for v in self.cost.values()):
            raise ValueError("无效网关价格")
        return (
            "input" in self.cost
            and "output" in self.cost
            and (self.usd_per_million or (len(self.cost) == 4 and not any(self.cost.values())))
        )


def info(provider, model):
    ns = namespace(provider)
    db = database()
    item = db["providers"].get(ns, {}).get("models", {}).get(model, {})
    modes = item.get("inputs", ["text"])
    if provider == "openai-chat" and model in {
        x.strip() for x in scope.get("VREPORT_CHAT_IMAGE_MODELS", "").split(",") if x.strip()
    }:
        modes = sorted(set(modes) | {"image"})
    rates = item.get("cost", {})
    source = "models.dev"
    configured_output = None
    if provider == "openai-chat" and scope.get("VREPORT_CHAT_METADATA"):
        raw = json.loads(scope.get("VREPORT_CHAT_METADATA")).get(model)
        if raw is not None:
            meta = GatewayMetadata.model_validate(raw)
            configured_output = meta.max_output
            item = {
                **item,
                **meta.model_dump(
                    exclude_none=True, include={"context", "max_input", "max_output", "reasoning"}
                ),
            }
            if meta.reasoning is False:
                item["efforts"] = []
            if meta.image is not None:
                modes = sorted((set(modes) - {"image"}) | ({"image"} if meta.image else set()))
            if meta.cost:
                rates = meta.cost if meta.priced() else {}
                source = "gateway" if rates else "unverified"

    if provider == "openai-chat" and scope.get("VREPORT_CHAT_RATES"):
        try:
            overrides = json.loads(scope.get("VREPORT_CHAT_RATES"))
            if not isinstance(overrides, dict):
                raise ValueError
            if model in overrides:
                row = overrides[model]
                if (
                    not isinstance(row, list)
                    or len(row) not in (3, 4)
                    or not all(valid_rate(v) for v in row)
                ):
                    raise ValueError
                rates = dict(zip(RATE_KEYS[: len(row)], row, strict=True))
                source = "operator"
        except (TypeError, ValueError, OverflowError):
            raise ValueError("VREPORT_CHAT_RATES 应为模型 ID 到三或四项美元单价的映射") from None
    policy = models.options(provider, model)
    if policy.inputs is not None:
        modes = policy.inputs
    if policy.rates is not None:
        rates = dict(zip(RATE_KEYS, policy.rates, strict=False))
        source = "operator"
    if policy.max_output is not None:
        configured_output = policy.max_output
    item = {
        **item,
        **policy.model_dump(
            exclude_none=True,
            include={"context", "max_input", "max_output", "reasoning", "efforts"},
        ),
    }
    if policy.reasoning is False:
        item["efforts"] = []
    return dict(
        configured_output=configured_output,
        max_input=item.get("max_input"),
        rate_source=source,
        catalog=ns,
        model=model,
        matched=bool(item),
        updated=db["updated"],
        inputs=modes,
        context=item.get("context"),
        max_output=item.get("max_output"),
        reasoning=item.get("reasoning"),
        efforts=item.get("efforts", []),
        deprecated=item.get("deprecated", False),
        usd_per_million=rates,
    )


def valid_rate(v):
    return type(v) in (int, float) and math.isfinite(v) and v >= 0


def discover(provider, *, details_for=None):
    """Explicit list-only lookup; do not treat catalog presence as authorization."""
    from ..report_eval.direct import auth_headers
    from . import config

    if provider == config.CODEX:
        raise ValueError("Codex 不提供此查询，请使用 --list-models")
    key = scope.get(config.credential(provider))
    url = config.base_url(provider) + "/models"
    headers = {"x-goog-api-key": key} if provider == config.GEMINI else auth_headers(key)
    names = set()
    params = {}
    for _ in range(20):
        result = httpx.get(url, headers=headers, params=params, timeout=20, follow_redirects=False)
        result.raise_for_status()
        data = result.json()
        if provider != config.GEMINI:
            if details_for is not None and provider == config.CHAT:
                rows = [m for m in data["data"] if m.get("id") == details_for]
                if len(rows) != 1:
                    raise LookupError("接口未返回唯一匹配模型")
                return GatewayMetadata.from_row(rows[0])
            names.update(m["id"] for m in data["data"])
            break
        names.update(
            m["name"].removeprefix("models/")
            for m in data["models"]
            if "generateContent" in m.get("supportedGenerationMethods", [])
        )
        if not data.get("nextPageToken"):
            break
        params = {"pageToken": data["nextPageToken"]}
    return sorted(names)
