"""Do not infer the billing channel from a model ID shared across providers."""

from ..report_eval.costs import RATES, estimate, responses_cost
from .config import CODEX, RESPONSES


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
    if raw is None or model not in RATES:
        return
    try:
        if provider == CODEX:
            record["api_equivalent"] = estimate(raw, RATES[model])
        elif provider == RESPONSES:
            record["cost"] = responses_cost(model, raw)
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
