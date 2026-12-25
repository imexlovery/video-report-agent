"""Do not infer the billing channel from a model ID shared across providers."""

import time
from decimal import Decimal

from ..report_eval.costs import RATES, estimate, responses_cost
from .catalog import info
from .config import CODEX, RESPONSES, custom_endpoint, search_price
from .price import price


def record_result(record, provider, result):
    model = result.get("model")
    if not isinstance(model, str) or not model.strip() or not model.isprintable():
        raise ValueError("供应商返回无效的模型标识")
    raw = result.get("usage")
    if not isinstance(raw, dict):
        raw = None
    record.update(model=model, usage=raw)
    if (provider == CODEX) != (result.get("subscription") is True):
        raise ValueError("计费渠道与回执不一致")
    if provider == CODEX:
        record.update(media_reads=result.get("media_reads", 0))
        if result.get("failure"):
            record["failure"] = result["failure"]
        if result.get("reconnects"):
            record["reconnects"] = result["reconnects"]
        if result.get("media_reads") and "verified_windows" in result:
            record["verified_windows"] = result["verified_windows"]
    if record.get("name") == "term-search":
        record["web_search_calls"] = result.get("web_search_calls", 0)
    if raw is None:
        return
    try:
        quote = info(provider, model)
        cost = None
        if quote["matched"] or quote["rate_source"] in ("operator", "gateway"):
            cost = price(quote, raw, record.get("started_at", time.time()))
        if (
            cost is None
            and model in RATES
            and quote["rate_source"] == "models.dev"
            and not custom_endpoint(provider)
        ):
            if (
                provider == CODEX
                and raw.get("total_tokens", raw["input_tokens"] + raw["output_tokens"])
                == raw["input_tokens"] + raw["output_tokens"]
            ):
                cost = estimate(raw, RATES[model])
            elif provider == RESPONSES:
                cost = responses_cost(model, raw)
            if cost is not None:
                cost["source"] = "built-in"
        if cost is None:
            record["pricing_status"] = "unknown"
        else:
            if record.get("web_search_calls"):
                # Standard Responses web search, plus search content in token usage.
                rate = search_price(provider,model)
                if rate is None:
                    record["pricing_status"] = "unknown"
                    return
                fee = Decimal(str(rate)) * record["web_search_calls"]
                cost.update(web_search_usd=fee, total_usd=Decimal(str(cost["total_usd"])) + fee)
            record["api_equivalent" if provider == CODEX else "cost"] = cost
            if provider == CODEX and result.get("media_reads") and cost.get("context_threshold"):
                # Codex reports a whole turn, including tool continuations. Its sum cannot
                # establish the size of the individual prompts that determine the rate.
                base = dict(quote["usd_per_million"])
                base.pop("tiers", None)
                base.pop("context_over_200k", None)
                short = price(dict(quote, usd_per_million=base), raw, record.get("started_at"))
                if short:
                    record["pricing_status"] = "aggregate_context_unknown"
                    record["api_equivalent_range"] = dict(
                        short_usd=short["total_usd"], long_usd=cost["total_usd"]
                    )
    except (KeyError, TypeError, ValueError, AttributeError):
        # Preserve a usable article when the provider did not supply enough billing detail.
        record["pricing_status"] = "unknown"


def counts(raw):
    if not isinstance(raw, dict):
        return {}
    inputs, outputs = raw.get("input_tokens"), raw.get("output_tokens")
    if any(type(n) is not int or n < 0 for n in (inputs, outputs)):
        return {}
    details = raw.get("input_tokens_details") or {}
    if not isinstance(details, dict):
        details = {}
    read = raw.get("cached_input_tokens", details.get("cached_tokens"))
    write = raw.get("cache_write_input_tokens", details.get("cache_write_tokens", 0))
    result = dict(totalTokens=inputs + outputs, output=outputs)
    if all(type(n) is int and n >= 0 for n in (read, write)) and read + write <= inputs:
        result.update(input=inputs - read - write, cacheRead=read, cacheWrite=write)
    else:
        result["inputTotal"] = inputs
    return result
