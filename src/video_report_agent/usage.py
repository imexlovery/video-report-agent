"""Per-run token and cost estimates shared by benchmarks and callers."""

import json
import logging
import math
import os
import tempfile
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from .media_config import QWEN_FILETRANS_MODEL
from .run_files import jsonl_objects, read_object

# Bump for schema OR counting/pricing semantics changes, even if fields stay identical.
USAGE_CACHE_VERSION = 6


def number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def is_deepseek_v41_busy_hour(at):
    """QwenAI/Alibaba's daily Beijing busy window for DeepSeek V4.1 Flash (08:00–22:00)."""
    local = datetime.fromtimestamp(at, ZoneInfo("Asia/Shanghai"))
    return 8 <= local.hour < 22


def cny_cost(message, received_at=None):
    """QwenAI Beijing list-price estimate from Pi's disjoint token counters.

    Prices checked 2026-09-21: help.aliyun.com/zh/model-studio/
    {deepseek-v4-1-flash,qwen3-7-flash,qwen3-8-flash}.
    Pi's native cost remains USD; do not relabel or overwrite it.
    """
    if message.get("provider") != "qwenai":
        return None
    model = message.get("model")
    usage = message.get("usage") or {}
    counters = [usage.get(key, 0) for key in ("input", "output", "cacheRead", "cacheWrite")]
    if not all(number(n) for n in counters) or not sum(counters):
        return None
    if "input" not in usage or "output" not in usage:
        return None
    input_tokens, output, cached, written = counters
    period = None
    if model == "deepseek-v4.1-flash":
        # Pi message.timestamp is request-start epoch milliseconds. Alibaba's current
        # pricing page defines the busy window by clock time, without weekday/holiday
        # exceptions: https://help.aliyun.com/zh/model-studio/model-pricing
        timestamp = message.get("timestamp")
        at = timestamp / 1000 if number(timestamp) else received_at
        if not number(at) or written:
            return None
        try:
            peak = is_deepseek_v41_busy_hour(at)
        except (ValueError, OverflowError, OSError, NotImplementedError):
            return None
        factor = 2 if peak else 1
        rates = (1 * factor, 4 * factor, 0.1 * factor, 0)
        period = "peak" if peak else "off_peak"
    elif model in ("qwen3.7-flash", "qwen3.7-flash-2026-07-15"):
        prompt = input_tokens + cached + written
        tier = 0 if prompt <= 32768 else 1 if prompt <= 262144 else 2
        rates = [(0.2, 0.8, 0.04, 0.25), (0.6, 2.4, 0.12, 0.75), (1.2, 4.8, 0.24, 1.5)][tier]
    elif model == "qwen3.8-flash":
        rates = (0.8, 2.7, 0.1, 1.25)
    else:
        return None
    costs = {
        key: n * rate / 1_000_000
        for key, n, rate in zip(("input", "output", "cacheRead", "cacheWrite"), counters, rates)
    }
    return {
        "currency": "CNY",
        "total": sum(costs.values()),
        **costs,
        "period": period,
        "basis": "qwenai_beijing_list_price",
    }


def _visual_call(run):
    invocation = read_object(run / "visual" / "invocation.json")
    if not invocation.get("request_count") or invocation.get("status") not in {
        "completed", "failed"
    }:
        return None
    raw = read_object(run / "visual" / "usage.json")
    if "totalTokens" in raw:
        tokens = raw
    else:
        # Historical direct DeepSeek responses keep their original usage schema.
        cached = raw.get("prompt_cache_hit_tokens", 0)
        tokens = {"input": raw.get("prompt_tokens", 0) - cached,
                  "output": raw.get("completion_tokens", 0), "cacheRead": cached,
                  "cacheWrite": 0, "totalTokens": raw.get("total_tokens", 0)}
    return {
        "message": {"role": "assistant", "provider": invocation.get("provider", "deepseek"),
                    **({"timestamp": round(invocation["started_at"] * 1000)}
                       if invocation.get("started_at") is not None else {}),
                    "model": invocation.get("model", "deepseek-flash"),
                    "stopReason": "stop" if invocation.get("status") == "completed" else "error",
                    "usage": tokens},
        "received_at": invocation.get("finished_at"), "stage": "visual",
    }


def _model_calls(run):
    from .report_runtime.bridge import calls as next_calls

    for event in jsonl_objects(run / "pi.events.jsonl", complete_lines=True):
        message = event.get("message")
        if event.get("type") != "message_end" or not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        yield "pi", {
            "message": {
                key: message[key]
                for key in ("provider", "model", "timestamp", "usage", "stopReason")
                if key in message
            },
            "received_at": event.get("_trace_received_at"),
        }
    for event in next_calls(run):
        yield "next", event
    if visual := _visual_call(run):
        yield "visual", visual


def _llm_costs(run, *, collected=None):
    """Count only completed assistant-message events, never streamed usage copies."""
    calls, tokens, estimates, cny_estimates, unknown = 0, 0, [], [], 0
    for source, event in _model_calls(run):
        if collected is not None:
            collected.append(event)
        calls += 1
        message = event["message"]
        usage = message.get("usage") or {}
        count = usage.get("totalTokens")
        if number(count):
            tokens += count
        if source == "next":
            if "cost" in usage:
                estimates.append(usage["cost"]["total"])
            else:
                unknown += 1
            continue
        # Zero-filled custom pricing and failed calls do not prove free usage.
        estimate = cny_cost(message, event.get("received_at"))
        cost = (usage.get("cost") or {}).get("total")
        if estimate is not None:
            cny_estimates.append(estimate["total"])
        elif number(cost) and cost > 0:
            estimates.append(cost)
        else:
            unknown += 1
    return {
        "llm_calls": calls,
        "tokens": tokens,
        "llm_usd_estimate": sum(estimates) if estimates else None,
        "llm_cny_estimate": sum(cny_estimates) if cny_estimates else None,
        "llm_unpriced_calls": unknown,
    }


def _asr_costs(run, status, asr_rate, asr=None):
    if asr is None:
        asr = read_object(run / "asr.json")
    usage = asr.get("usage") or {}
    duration = usage.get("content_duration_ms")
    asr_cost, asr_basis = None, "unknown"
    if status.get("transcript_reused_from") or status.get("asr_reused_from"):
        asr_cost, asr_basis = 0, "reused"
    elif status.get("asr_performed") is False:
        asr_cost, asr_basis = 0, "not_used"
    elif asr.get("backend") == "mlx":
        asr_cost, asr_basis = 0, "local"
    elif asr.get("model") == QWEN_FILETRANS_MODEL:
        service_usage = usage.get("service_usage") or {}
        input_tokens = service_usage.get("input_tokens")
        output_tokens = service_usage.get("output_tokens")
        if number(input_tokens) and number(output_tokens):
            # DashScope Beijing list price per million tokens, checked 2026-11-18.
            # https://help.aliyun.com/zh/model-studio/qwen-audio-3-1-asr-flash-filetrans
            asr_cost = (input_tokens * 0.8 + output_tokens * 2.7) / 1_000_000
            asr_basis = "token_estimate"
    elif (
        asr.get("backend") == "paraformer"
        and number(duration)
        and asr_rate is not None
    ):
        asr_cost, asr_basis = duration / 1000 * asr_rate, "duration_estimate"
    return {
        "asr_cny_estimate": asr_cost,
        "asr_basis": asr_basis,
    }


def call_costs(run, status, asr_rate):
    """Calculate current estimates without reading or writing a cache."""
    return {**_llm_costs(run), **_asr_costs(run, status, asr_rate)}


def record_statistics(store, run, status):
    """Statistics are supplementary, never a change to an already computed outcome."""
    try:
        store.statistics(run.name, execution_statistics(run, status))
    except Exception as exc:
        logging.warning("Could not record statistics for %s (%s)", run.name, type(exc).__name__)


def execution_statistics(run, status):
    """Structured facts captured by the trusted host before cancellation removes exports."""
    calls = []
    costs = _llm_costs(run, collected=calls)
    asr = read_object(run / "asr.json")
    attempts_file = run / "model-attempts.jsonl"
    attempts = (
        list(jsonl_objects(attempts_file, complete_lines=True)) if attempts_file.is_file() else None
    )
    return {
        **costs,
        **_asr_costs(run, status, None, asr),
        "pipeline_events": list(jsonl_objects(run / "run.trace.jsonl")),
        "model_calls": calls,
        "model_attempts": attempts,
        "models": sorted(
            {call["message"]["model"] for call in calls if call["message"].get("model")}
        ),
        "duration_ms": read_object(run / "transcript-manifest.json").get("duration_ms"),
        "asr": asr,
    }


def _signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    # Metadata precision depends on the host filesystem; this is not a content hash.
    return {
        "device": stat.st_dev,
        "inode": stat.st_ino,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "ctime_ns": stat.st_ctime_ns,
    }


@lru_cache(maxsize=512)
def _cached_asr_metadata(path, signature):
    asr = read_object(path)
    return {
        "backend": asr.get("backend"),
        "model": asr.get("model"),
        "usage": asr.get("usage"),
    }


def _valid_llm(value):
    return (
        isinstance(value, dict)
        and set(value)
        == {
            "llm_calls",
            "tokens",
            "llm_usd_estimate",
            "llm_cny_estimate",
            "llm_unpriced_calls",
        }
        and all(number(value[key]) for key in ("llm_calls", "tokens", "llm_unpriced_calls"))
        and all(
            value[key] is None or number(value[key])
            for key in ("llm_usd_estimate", "llm_cny_estimate")
        )
    )


def _write_cache(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            prefix=".usage-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream)
        os.replace(temporary, path)
    except OSError:
        pass  # Caching is optional; a write failure must not hide computed usage.
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _llm_signature(run):
    path = run / "pi.events.jsonl"
    return {
        "pi": _signature(path),
        "next": _signature(run / "next/receipt.json"),
        "visual_usage": _signature(run / "visual" / "usage.json"),
        "visual_invocation": _signature(run / "visual" / "invocation.json"),
    }


def cached_call_costs(run, status, asr_rate):
    """Reuse LLM estimates and ASR metadata; recalculate ASR cost for each call."""
    signature = _llm_signature(run)
    cache_path = run / "usage.json"
    cache = read_object(cache_path)
    llm = cache.get("llm")
    if not (
        cache.get("version") == USAGE_CACHE_VERSION
        and "source" in cache
        and cache["source"] == signature
        and _valid_llm(llm)
    ):
        llm = _llm_costs(run)
        if signature == _llm_signature(run):
            _write_cache(
                cache_path,
                {
                    "version": USAGE_CACHE_VERSION,
                    "source": signature,
                    "llm": llm,
                },
            )
    asr_path = run / "asr.json"
    signature = _signature(asr_path)
    metadata = _cached_asr_metadata(asr_path, tuple(signature.items()) if signature else None)
    return {**llm, **_asr_costs(run, status, asr_rate, metadata)}
