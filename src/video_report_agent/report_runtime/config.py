"""Native model routing. Persist the selection, never the credential or an endpoint."""

import os

from ..report_eval.costs import RATES
from .codex import login

MODELS = tuple(RATES)
LEVELS = ("low", "medium", "high")


def runtime():
    name = os.getenv("VREPORT_RUNTIME", "pi")
    if name not in ("pi", "next"):
        raise ValueError("VREPORT_RUNTIME 仅支持 pi 或 next")
    return name


def selection(model=None, thinking=None, *, provider="openai-codex"):
    if provider != "openai-codex":
        raise ValueError("Next 仅使用 Codex 的 ChatGPT 订阅")
    if model is None:
        model = os.getenv("VREPORT_MODEL") or "gpt-6.2-sol"
    if thinking is None:
        thinking = os.getenv("VREPORT_THINKING", "high" if model == "gpt-6.2-sol" else "low")
    if model not in MODELS or thinking not in LEVELS:
        raise ValueError("Next 模型或思考档位无效，请检查 VREPORT_MODEL 和 VREPORT_THINKING")
    return dict(provider=provider, model=model, thinking=thinking)


def credential():
    login()
    return "codex-chatgpt"


def settings(*, terms=False, verify=False, public=False):
    try:
        limit = int(os.getenv("VREPORT_MAX_CALLS", "4"))
    except ValueError:
        raise ValueError("VREPORT_MAX_CALLS 需要整数") from None
    if not 1 <= limit <= 6:
        raise ValueError("VREPORT_MAX_CALLS 范围为 1 到 6")
    if public and verify:
        raise ValueError("Public 暂不接受媒体插件")
    return dict(terms=bool(terms or verify), verify=bool(verify), public=public, max_calls=limit)
