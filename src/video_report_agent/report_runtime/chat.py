"""One Chat Completions call. Only completion text enters the report."""

import json
import time

import httpx

from ..api_auth import auth_headers
from . import config
from .attempts import PROVIDER_CODES, InterruptedCall, checkpoint, request_timeout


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


def chat(key, url, *, deepseek=False):
    headers = auth_headers(key)
    provider = config.DEEPSEEK if deepseek else config.CHAT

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
        policy = config.chat_options(provider, model)
        output_field = policy["token_field"]
        if output_field != "omit":
            payload[output_field] = limit
        fmt = policy["thinking_format"]
        if fmt == "thinking" and (effort != "default" or policy["thinking_enabled"] is not None):
            enabled = effort != "none" if effort != "default" else policy["thinking_enabled"]
            payload["thinking"] = {"type": "enabled" if enabled else "disabled"}
        if effort != "default" and (
            fmt == "reasoning_effort" or fmt == "thinking" and effort != "none"
        ):
            payload["reasoning_effort"] = effort
        if not policy["stream"]:
            res = httpx.post(
                url,
                json=payload,
                headers=headers,
                timeout=request_timeout(240),
                follow_redirects=False,
            )
            res.raise_for_status()
            data = res.json()
        else:
            data = _stream(url, headers, payload)
            if data.get("failure"):
                return dict(
                    model=data.get("model") or model,
                    usage=usage(data.get("usage")),
                    status="failed",
                    text="",
                    failure=data["failure"],
                )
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


def _stream(url, headers, payload):
    payload.update(stream=True, stream_options={"include_usage": True})
    info = dict(headers_received=False, events_received=0, phase="waiting_headers")
    checkpoint(response_stream=info)
    start = time.monotonic()
    with httpx.stream(
        "POST",
        url,
        json=payload,
        headers=headers,
        timeout=request_timeout(240),
        follow_redirects=False,
    ) as response:
        info.update(headers_received=True, http_status=response.status_code, phase="receiving")
        checkpoint()
        if not response.is_success:
            response.read()
            response.raise_for_status()
        if (
            response.headers.get("content-type", "").split(";")[0].strip().lower()
            == "application/json"
        ):
            # Some compatible endpoints ignore stream=true. Never send a second request.
            response.read()
            data = response.json()
            info["phase"] = "json"
            return data
        return _consume(response, info, start)


def _consume(response, info, start):
    data = {}
    parts = []
    finish = None

    def failed(reason="malformed_event"):
        return dict(data, failure=reason)

    def provider_error(error):
        info["provider_error"] = True
        code = error.get("code") if isinstance(error, dict) else None
        return failed(code if code in PROVIDER_CODES else "server_error")

    error_event = False
    lines = response.iter_lines()
    for line in lines:
        if (
            not error_event
            and not info["events_received"]
            and "content-type" not in response.headers
            and line.lstrip().startswith("{")
        ):
            # Legacy endpoints may omit the media type entirely.
            info["phase"] = "json"
            return json.loads("\n".join([line, *lines]))
        if line.startswith("event:") and line[6:].strip() == "error":
            error_event = True
            continue
        if error_event and not line:
            return provider_error(None)
        if not line or line.startswith((":", "event:", "id:", "retry:")):
            continue
        if not line.startswith("data:"):
            return failed()
        value = line[5:].strip()
        if value == "[DONE]" and error_event:
            return provider_error(None)
        if value == "[DONE]":
            if not finish:
                break
            info["phase"] = "done"
            data["choices"] = [dict(finish_reason=finish, message=dict(content="".join(parts)))]
            return data
        try:
            event = json.loads(value)
        except ValueError:
            return failed()
        if not isinstance(event, dict):
            return failed()
        info["events_received"] += 1
        if event.get("model"):
            data["model"] = event["model"]
        if event.get("usage") is not None:
            data["usage"] = event["usage"]
        if event.get("error") is not None:
            return provider_error(event["error"])
        if error_event:
            return provider_error(event)
        choices = event.get("choices")
        if choices == []:
            continue
        choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
        if not isinstance(choice, dict) or choice.get("index", 0) != 0 or finish:
            return failed()
        if choice.get("error") is not None:
            return provider_error(choice["error"])
        delta = choice.get("delta", {})
        if not isinstance(delta, dict) or delta.get("tool_calls") or delta.get("function_call"):
            return failed()
        if delta.get("error") is not None:
            return provider_error(delta["error"])
        if delta.get("refusal"):
            data["failure"] = "output_content_rejected"
        text = delta.get("content")
        if text is not None and not isinstance(text, str):
            return failed()
        if text:
            parts.append(text)
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        reasoning = isinstance(reasoning, str) and bool(reasoning.strip())
        if "latency_ms" not in info and ((text and text.strip()) or reasoning):
            info.update(
                latency_ms=(time.monotonic() - start) * 1000,
                response_kind="reasoning" if reasoning else "text",
            )
            checkpoint()
        finish = choice.get("finish_reason")
    if error_event:
        return provider_error(None)
    raise InterruptedCall("Chat stream ended early")
