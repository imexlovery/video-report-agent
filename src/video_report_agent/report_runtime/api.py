"""No tool definitions, hidden follow-up requests or provider fallback."""

import json

import httpx

from ..report_eval.direct import auth_headers


def responses(key):
    headers = auth_headers(key)

    def request(model, effort, prompt, media, limit):
        payload = dict(
            model=model,
            reasoning=dict(effort=effort),
            store=False,
            max_output_tokens=limit,
            input=[dict(role="user", content=[dict(type="input_text", text=prompt), *media])],
        )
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
            for msg in data["output"]
            if msg["type"] == "message"
            for part in msg["content"]
            if part["type"] == "output_text"
        )
        return dict(model=data["model"], usage=data["usage"], text=text, status=data["status"])

    return request
