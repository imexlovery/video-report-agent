"""Catalog prices are USD estimates per million tokens, not an invoice."""

from datetime import datetime, timezone
from decimal import Decimal

from .catalog import valid_rate


def price(entry, usage, at):
    rates = entry["usd_per_million"]
    details = usage.get("input_tokens_details") or {}
    n, out = usage.get("input_tokens"), usage.get("output_tokens")
    c = usage.get("cached_input_tokens", details.get("cached_tokens"))
    flat_gateway = entry["rate_source"] in ("gateway", "operator")
    write = details.get("cache_write_tokens", usage.get("cache_write_input_tokens", 0))
    if (
        not rates
        or usage.get("inconsistent")
        or any(type(v) is not int or v < 0 for v in (n, out, write))
        or usage.get("total_tokens", n + out) != n + out
        or write > n
    ):
        return None
    # Missing cache hits cannot change an explicit zero quote. Do not invent a split.
    if (
        c is None
        and flat_gateway
        and not usage.get("audio_tokens")
        and all(rates.get(k) == 0 for k in ("input", "output", "cache_read", "cache_write"))
    ):
        return dict(
            source=entry["rate_source"], model=entry["model"], rates=rates, total_usd=Decimal(0)
        )
    if type(c) is not int or c < 0 or write + c > n:
        return None
    if write and not flat_gateway:
        ttl = details.get("cache_write_tokens_details") or {}
        if (
            entry["catalog"] != "openai"
            or ttl.get("ttl_30m_tokens") != write
            or ttl.get("ttl_12h_tokens", 0) != 0
        ):
            return None
    audio = usage.get("audio_tokens", 0)
    if type(audio) is not int or audio < 0 or audio > n or (audio and (c or write)):
        return None
    tier = 0
    for row in rates.get("tiers", []):
        rule = row["tier"]
        if rule.get("type") != "context":
            return None
        if n > rule["size"] > tier:
            rates = row
            tier = rule["size"]
    if rates.get("context_over_200k") and n > 200000 and not rates.get("tiers"):
        rates = rates["context_over_200k"]
    thought = usage.get("reasoning_output_tokens", 0)
    if type(thought) is not int or not 0 <= thought <= out:
        return None
    if (
        rates.get("reasoning", rates["output"]) != rates["output"]
        and "reasoning_output_tokens" not in usage
    ):
        return None
    factor = 1
    period = "standard"
    if entry["catalog"] == "deepseek" and entry["rate_source"] == "models.dev":
        # Published low-rate baseline, weekday peak estimate excluding holiday adjustments.
        dt = datetime.fromtimestamp(at, timezone.utc)
        peak = dt.weekday() < 5 and (1 <= dt.hour < 4 or 6 <= dt.hour < 10)
        factor = 2 if peak else 1
        period = "weekday_peak_estimate" if peak else "off_peak"
    amounts = {
        "fresh": n - c - audio - write,
        "write_30m": write,
        "cached": c,
        "audio": audio,
        "output": out - thought,
        "reasoning": thought,
    }
    rates_used = {
        "fresh": rates["input"],
        "write_30m": rates.get("cache_write"),
        "cached": rates.get("cache_read"),
        "audio": rates.get("input_audio"),
        "output": rates["output"],
        "reasoning": rates.get("reasoning", rates["output"]),
    }
    if flat_gateway:
        amounts["cache_write"] = amounts.pop("write_30m")
        rates_used["cache_write"] = rates_used.pop("write_30m")
    result = dict(
        source=entry["rate_source"],
        catalog=entry["catalog"],
        updated=entry["updated"],
        model=entry["model"],
        period=period,
        context_threshold=tier,
        rates={},
        **amounts,
    )
    total = Decimal(0)
    for name, amount in amounts.items():
        if not amount:
            continue
        rate = rates_used[name]
        if not valid_rate(rate):
            return None
        unit = Decimal(str(rate)) * factor
        result["rates"][name] = unit
        total += unit * amount / 1_000_000
    result["total_usd"] = total
    return result
