"""Bind a single transport per run. No credential probing or fallback across channels."""

from . import api, chat, config, scope
from .codex import codex
from .gemini import gemini


def bind(chosen, shared=""):
    provider = chosen["provider"]
    if provider == config.CODEX:
        # The CLI rechecks ChatGPT login before each invocation.
        return codex
    secret = scope.get(config.credential(provider))
    if provider == config.GEMINI:
        return gemini(secret)
    if provider == config.RESPONSES:
        return api.responses(
            secret, shared=shared if config.explicit_cache(provider, chosen["model"]) else ""
        )
    if provider in (config.DEEPSEEK, config.CHAT):
        return chat.chat(
            secret,
            config.endpoint(provider),
            deepseek=provider == config.DEEPSEEK,
            token_field=config.chat_limit()
            if provider == config.CHAT
            else config.PROTOCOLS[provider]["token_field"],
        )
    raise ValueError("未配置的 Provider")
