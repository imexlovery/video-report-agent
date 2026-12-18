"""One non-streaming Chat Completions call. Only completion text enters the report."""

import httpx

from ..report_eval.direct import auth_headers
from .attempts import request_timeout


def usage(raw):
    if not isinstance(raw, dict):
        return None
    inputs, output = raw.get("prompt_tokens"), raw.get("completion_tokens")
    if any(type(v) is not int or v < 0 for v in (inputs, output)):
        return None
    details = raw.get("prompt_tokens_details")
    hit = details.get("cached_tokens") if isinstance(details, dict) else None
    hit = raw.get("prompt_cache_hit_tokens", hit)
    miss = raw.get("prompt_cache_miss_tokens")
    if hit is None and type(miss) is int:
        hit = inputs - miss
    if (
        type(hit) is not int
        or not 0 <= hit <= inputs
        or (miss is not None and (type(miss) is not int or miss + hit != inputs))
    ):
        hit = None
    result = dict(input_tokens=inputs, output_tokens=output, total_tokens=inputs + output)
    if hit is None and (miss is not None or raw.get("prompt_cache_hit_tokens") is not None):
        result["inconsistent"] = True
    if raw.get("total_tokens", inputs + output) != inputs + output:
        result["inconsistent"] = True
    if isinstance(details, dict):
        if "cache_write_tokens" in details:
            result["cache_write_input_tokens"] = details["cache_write_tokens"]
        if details.get("cached_tokens", hit) != hit:
            result["inconsistent"] = True
    if hit is not None:
        result["cached_input_tokens"] = hit
    details = raw.get("completion_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if type(reasoning) is int and 0 <= reasoning <= output:
        result["reasoning_output_tokens"] = reasoning
    return result


def chat(key, url, *, deepseek=False, token_field="max_tokens"):
    headers = auth_headers(key)

    def request(model, effort, prompt, media, limit):
        content = [dict(type="text", text=prompt)]
        for part in media:
            if part.get("type") == "input_text":
                content.append(dict(type="text", text=part["text"]))
            elif part.get("type") == "input_image":
                content.append(dict(type="image_url", image_url=dict(url=part["image_url"])))
            else:
                raise ValueError("Chat 不支持原始音视频")
        payload = dict(
            model=model, messages=[dict(role="user", content=content if media else prompt)]
        )
        if token_field != "omit":
            if not deepseek:
                from .catalog import info

                profile = info("openai-chat", model)
                for key in ("max_output", "context"):
                    cap = profile.get(key)
                    if type(cap) is int and cap > 0:
                        limit = min(limit, cap)
            payload[token_field] = limit
        if effort != "default":
            if deepseek:
                payload["thinking"] = {"type": "disabled" if effort == "none" else "enabled"}
            if not deepseek or effort != "none":
                payload["reasoning_effort"] = effort
        res = httpx.post(
            url, json=payload, headers=headers, timeout=request_timeout(240), follow_redirects=False
        )
        res.raise_for_status()
        data = res.json()
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else {}
        msg = choice.get("message") or {}
        text = msg.get("content")
        valid = (
            choice.get("finish_reason") == "stop"
            and isinstance(text, str)
            and not msg.get("tool_calls")
            and not msg.get("function_call")
            and not msg.get("refusal")
            and not data.get("error")
        )
        return dict(
            model=data.get("model") or model,
            usage=usage(data.get("usage")),
            text=text if valid else "",
            status="completed" if valid else "failed",
            **(
                {"failure": "output_content_rejected"}
                if choice.get("finish_reason") == "content_filter" or msg.get("refusal")
                else {"failure": "length"}
                if choice.get("finish_reason") == "length"
                else {}
            ),
        )

    return request
