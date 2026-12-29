"""Catalog prices are USD estimates per million tokens, not an invoice."""

from datetime import datetime, timezone
from decimal import Decimal

from .models import valid_rate


def cache_write_count(usage, details):
    count = usage.get("cache_write_input_tokens", details.get("cache_write_tokens", 0))
    other = details.get("cache_write_tokens", count)
    return count if type(other) is int and count == other else None


def price(entry, usage, at):
    rates = entry["usd_per_million"]
    details = usage.get("input_tokens_details") or {}
    n, out = usage.get("input_tokens"), usage.get("output_tokens")
    c = usage.get("cached_input_tokens", details.get("cached_tokens"))
    flat_gateway = entry["rate_source"] in ("gateway", "operator")
    write = cache_write_count(usage, details)
    if (
        not rates
        or usage.get("inconsistent")
        or any(type(v) is not int or v < 0 for v in (n, out, write))
        or usage.get("total_tokens", n + out) != n + out
        or write > n
    ):
        return None
    ttl = details.get("cache_write_tokens_details")
    long_write = 0
    if ttl is not None:
        if not isinstance(ttl, dict):
            return None
        short_write, long_write = ttl.get("ttl_30m_tokens", 0), ttl.get("ttl_12h_tokens", 0)
        if (
            any(type(n) is not int or n < 0 for n in (short_write, long_write))
            or short_write + long_write != write
        ):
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
        tier = 200000
    thought = usage.get("reasoning_output_tokens", 0)
    if type(thought) is not int or not 0 <= thought <= out:
        return None
    if (
        rates.get("reasoning", rates["output"]) != rates["output"]
        and "reasoning_output_tokens" not in usage
    ):
        return None
    # Missing cache hits cannot change an explicit zero quote. Do not invent a split.
    if (
        c is None
        and flat_gateway
        and not usage.get("audio_tokens")
        and (not thought or not rates.get("reasoning"))
        and (not long_write or rates.get("cache_write_12h") == 0)
        and all(rates.get(k) == 0 for k in ("input", "output", "cache_read", "cache_write"))
    ):
        return dict(
            source=entry["rate_source"], model=entry["model"], rates=rates, total_usd=Decimal(0)
        )
    if type(c) is not int or c < 0 or write + c > n:
        return None
    if write and not flat_gateway:
        return None
    audio = usage.get("audio_tokens", 0)
    if type(audio) is not int or audio < 0 or audio > n or (audio and (c or write)):
        return None
    factor = 1
    period = "standard"
    if peak := rates.get("weekday_peak_utc"):
        dt = datetime.fromtimestamp(at, timezone.utc)
        if dt.weekday() < 5 and any(start <= dt.hour < end for start, end in peak["hours"]):
            factor = peak["factor"]
            period = "weekday_peak_estimate"
        else:
            period = "off_peak"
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
    if long_write:
        amounts["cache_write"] -= long_write
        amounts["write_12h"] = long_write
        rates_used["write_12h"] = rates.get("cache_write_12h")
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
        unit = Decimal(str(rate)) * Decimal(str(factor))
        result["rates"][name] = unit
        total += unit * amount / 1_000_000
    result["total_usd"] = total
    return result
