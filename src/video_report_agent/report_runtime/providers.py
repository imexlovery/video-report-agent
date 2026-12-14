"""Bind a single transport per run. No credential probing or fallback across channels."""

import os

from . import api, chat, config
from .codex import codex
from .gemini import gemini


def bind(chosen, shared=""):
    provider = chosen["provider"]
    if provider == config.CODEX:
        # The CLI rechecks ChatGPT login before each invocation.
        return codex
    secret = os.environ[config.credential(provider)]
    if provider == config.GEMINI:
        return gemini(secret)
    if provider == config.RESPONSES:
        return api.responses(secret, shared=shared if chosen["model"] in config.MODELS else "")
    if provider == config.DEEPSEEK:
        return chat.chat(secret, "https://api.deepseek.com/chat/completions", deepseek=True)
    if provider == config.CHAT:
        return chat.chat(secret, config.chat_url(), token_field=config.chat_limit())
    raise ValueError("未配置的 Provider")
