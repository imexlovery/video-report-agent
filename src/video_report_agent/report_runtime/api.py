"""No tool definitions, hidden follow-up requests or provider fallback."""

import json

import httpx

from ..report_eval.direct import auth_headers


def content_blocks(prompt, media, shared):
    """Only a verbatim, immutable source may be shared. Never cache appended observations."""
    if not shared or not prompt.startswith(shared):
        return [dict(type="input_text", text=prompt), *media]
    blocks = [dict(type="input_text", text=shared, prompt_cache_breakpoint={"mode": "explicit"})]
    if prompt[len(shared) :]:
        blocks.append(dict(type="input_text", text=prompt[len(shared) :]))
    return [*blocks, *media]


def responses(key, *, shared=""):
    headers = auth_headers(key)

    def request(model, effort, prompt, media, limit):
        payload = dict(
            model=model,
            store=False,
            max_output_tokens=limit,
            input=[dict(role="user", content=content_blocks(prompt, media, shared))],
        )
        if effort != "default":
            payload["reasoning"] = {"effort": effort}
        if shared:
            payload["prompt_cache_options"] = {"mode": "explicit"}
        payload["stream"] = True
        with httpx.stream(
            "POST",
            "https://api.openai.com/v1/responses",
            json=payload,
            headers=headers,
            timeout=240,
        ) as result:
            result.raise_for_status()
            for line in result.iter_lines():
                if not line.startswith("data: {"):
                    continue
                event = json.loads(line[6:])
                if event["type"] in {
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                }:
                    data = event["response"]
                    break
            else:
                raise ValueError("响应流未结束，费用未知")
        text = "".join(
            part["text"]
            for msg in data.get("output") or []
            if msg["type"] == "message"
            for part in msg["content"]
            if part["type"] == "output_text"
        )
        return dict(model=data["model"], usage=data.get("usage"), text=text, status=data["status"])

    return request
