"""Estimate standard model charges from completed, disjoint API usage receipts."""

import argparse
import json
from decimal import Decimal
from pathlib import Path

# USD per million tokens, short context, standard, 2026-12-14.
# https://developers.openai.com/api/docs/pricing
RATES = {
    "gpt-6.3-astra": ("8", "0.40", "40"),
    "gpt-6.1-sol": ("2", "0.10", "10"),
    "gpt-6.2-sol": ("2", "0.10", "10"),
    "gpt-6.1-terra": ("1", "0.05", "5"),
    "gpt-6-luna": ("0.10", "0.01", "0.5"),
}
# Explicit prices rather than multipliers (rounding differs for small models).
WRITE = {
    "gpt-6.3-astra": ("10", "20"),
    "gpt-6.1-sol": ("2.50", "5"),
    "gpt-6.2-sol": ("2.50", "5"),
    "gpt-6.1-terra": ("1.25", "2.50"),
    "gpt-6-luna": ("0.125", "0.25"),
}


def estimate(usage, rates):
    """Cached input and reasoning output are already included in the parent counts."""
    if not isinstance(usage, dict):
        raise ValueError("缺少用量回执")
    total, cached, output = (
        usage.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens")
    )
    write = usage.get("cache_write_input_tokens", 0)
    reasoning = usage.get("reasoning_output_tokens", 0)
    if (
        any(type(n) is not int or n < 0 for n in (total, cached, output, write, reasoning))
        or cached > total
        or reasoning > output
        or write
    ):
        raise ValueError("用量缺失、矛盾或含未配置的缓存写入")
    counts = (total - cached, cached, output)
    if not isinstance(rates, (tuple, list)) or len(rates) != 3:
        raise ValueError("需要三项非负单价")
    prices = [Decimal(str(p)) for p in rates]
    if any(not p.is_finite() or p < 0 for p in prices):
        raise ValueError("需要三项非负单价")
    parts = [n * p / 1_000_000 for n, p in zip(counts, prices, strict=True)]
    return dict(
        fresh=counts[0],
        cached=cached,
        output=output,
        fresh_usd=parts[0],
        cached_usd=parts[1],
        output_usd=parts[2],
        total_usd=sum(parts),
    )


def responses_cost(model, raw):
    """Price one raw Responses usage. Both cache TTLs are subsets of total input."""
    details = raw["input_tokens_details"]
    ttl = details.get("cache_write_tokens_details") or {}
    half, long = ttl.get("ttl_30m_tokens", 0), ttl.get("ttl_12h_tokens", 0)
    count = details.get("cache_write_tokens", 0)
    total = raw["input_tokens"]
    if (
        any(type(n) is not int or n < 0 for n in (half, long, count, total))
        or count != half + long
        or raw.get("total_tokens", total + raw["output_tokens"]) != total + raw["output_tokens"]
    ):
        raise ValueError("缓存写入或总量不一致")
    usage = dict(
        input_tokens=total - count,
        cached_input_tokens=details["cached_tokens"],
        output_tokens=raw["output_tokens"],
    )
    prices, writes = RATES[model], WRITE[model]
    if total > 272_000:
        if model != "gpt-6.3-astra":
            raise ValueError("本模型长上下文费率未配置")
        prices, writes = ("16", "0.80", "60"), ("20", "40")
    bill = estimate(usage, prices)
    a, b = map(Decimal, writes)
    charge = (half * a + long * b) / 1_000_000
    bill.update(write_30m=half, write_12h=long, write_usd=charge)
    bill["total_usd"] += charge
    return bill


def invoice(records, rates=RATES):
    """A receipt id identifies a single billed turn or a disjoint session total."""
    rows = {}
    for record in records:
        key, model = record.get("id"), record.get("model")
        if not isinstance(key, str) or not key.strip() or key in rows:
            raise ValueError("回执编号缺失或重复")
        if model not in rates:
            raise ValueError(f"未配置模型单价 {model}")
        usage = record.get("usage")
        if isinstance(usage, dict) and "input_tokens_details" in usage:
            if rates is not RATES:
                raise ValueError("原始 Responses 用量须使用内置含缓存写入的费率")
            bill = responses_cost(model, usage)
        else:
            bill = estimate(usage, rates[model])
        rows[key] = dict(model=model, **bill)
    if not rows:
        raise ValueError("没有可计价回执")
    return dict(rates=rates, rows=rows, total_usd=sum(r["total_usd"] for r in rows.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path)
    parser.add_argument("--rates", type=Path)
    args = parser.parse_args()
    source = json.loads(args.receipts.read_text())
    if isinstance(source, dict):
        source = [source] if "usage" in source else [r["meta"] for r in source.values()]
    prices = json.loads(args.rates.read_text(), parse_float=Decimal) if args.rates else RATES
    print(json.dumps(invoice(source, prices), default=str, ensure_ascii=False, indent=2))
