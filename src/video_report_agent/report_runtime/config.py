"""Resolve a logical route without inspecting unrelated credentials or loading Pi."""

import json
import os
import re
from hashlib import blake2s
from pathlib import Path
from urllib.parse import urlsplit

from ..report_eval.direct import auth_headers
from . import scope
from .catalog import info
from .codex import login

DEFAULT_MAX_CALLS = 6
CODEX = "openai-codex"
RESPONSES = "openai-responses"
CHAT = "openai-chat"
DEEPSEEK = "deepseek"
GEMINI = "gemini"
PROVIDERS = (CODEX, RESPONSES, CHAT, DEEPSEEK, GEMINI)
ASTRA = "gpt-6.3-astra"
MODELS = (ASTRA, "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna")
LEVELS = ("low", "medium", "high")


def runtime():
    name = os.getenv("VREPORT_RUNTIME", "pi")
    if name not in ("pi", "next"):
        raise ValueError("VREPORT_RUNTIME 仅支持 pi 或 next")
    return name


def provider_name(value=None):
    name = os.getenv("VREPORT_PROVIDER") if value is None else value
    if name not in PROVIDERS:
        raise ValueError("请显式选择有效的 VREPORT_PROVIDER 或 --provider")
    return name


def _codex_levels(model):
    home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    try:
        models = json.loads((home / "models_cache.json").read_text())["models"]
        for item in models:
            if item["slug"] == model:
                return [row["effort"] for row in item["supported_reasoning_levels"]]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return []


def levels(provider, model=None):
    """Use the selected transport's model metadata before protocol fallbacks."""
    profile = info(provider, model) if model else {}
    options = profile.get("efforts", [])
    if provider == CODEX:
        options = _codex_levels(model) or options
    choices = tuple(
        dict.fromkeys(
            v
            for v in options
            if isinstance(v, str) and v != "default" and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", v)
        )
    )
    if provider == CODEX:
        return tuple(v for v in choices if v != "none") or LEVELS
    if profile.get("reasoning") is False and not choices:
        return ("default",)
    if provider == DEEPSEEK:
        return ("default", "none", *(v for v in (choices or ("low", "high", "max")) if v != "none"))
    if choices:
        return ("default", *choices)
    if provider == GEMINI:
        return ("default",)
    if provider == CHAT:
        return ("default", "none", "minimal", *LEVELS, "xhigh")
    return ("default", "none", *LEVELS, "xhigh")


def media_capable(provider, model):
    return native_capable(provider, model) or image_capable(provider, model)


def native_capable(provider, model):
    if provider in (CODEX, RESPONSES):
        return model == ASTRA
    return provider == GEMINI and {"audio", "video"}.issubset(info(provider, model)["inputs"])


def image_capable(provider, model):
    return "image" in info(provider, model)["inputs"]


def selection(model=None, thinking=None, *, provider=None, defaults=True):
    provider = provider_name(provider)
    if defaults and model is None:
        model = os.getenv("VREPORT_MODEL")
    if defaults and thinking is None:
        thinking = os.getenv("VREPORT_THINKING")
    if model is None:
        model = {
            CODEX: "gpt-6.2-sol",
            RESPONSES: "gpt-6.2-sol",
            GEMINI: "gemini-3.8-flash",
            DEEPSEEK: "deepseek-flash",
        }.get(provider)
    if (
        not isinstance(model, str)
        or not model.strip()
        or model != model.strip()
        or not model.isprintable()
    ):
        raise ValueError("请指定有效的 Next 模型 ID")
    if provider == CHAT:
        info(provider, model)
    if provider == GEMINI:
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", model):
            raise ValueError("请使用 Gemini 模型 ID")
    if provider == CODEX and model not in MODELS:
        raise ValueError("Codex 未配置该模型")
    available = levels(provider, model)
    if thinking is None:
        if provider in (CHAT, DEEPSEEK) or model not in MODELS:
            thinking = "default"
        else:
            thinking = "high" if model == "gpt-6.2-sol" else "low"
        if thinking not in available:
            thinking = available[0]
    if thinking not in available:
        raise ValueError("所选 Provider 不支持该思考档位")
    return dict(provider=provider, model=model, thinking=thinking)


def chat_url():
    base = scope.get("VREPORT_CHAT_BASE_URL", "").strip().rstrip("/")
    try:
        url = urlsplit(base)
        host = url.hostname
        port = url.port
    except ValueError:
        raise ValueError("Chat API 地址无效") from None
    local = host in ("localhost", "127.0.0.1", "::1")
    placeholder_http = (
        base == scope.get("VREPORT_CHAT_HTTP_BASE_URL")
        and scope.get("VREPORT_CHAT_API_KEY") == "placeholder"
    )
    if (
        not host
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or "\\" in base
        or port == 0
        or any(c.isspace() for c in base)
        or not base.isprintable()
        or (url.scheme != "https" and not (url.scheme == "http" and (local or placeholder_http)))
    ):
        raise ValueError("Chat 需使用 HTTPS，远程 HTTP 仅允许显式指定的地址和占位凭据")
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def chat_limit():
    name = scope.get("VREPORT_CHAT_TOKEN_FIELD", "max_tokens")
    if name not in ("max_tokens", "max_completion_tokens", "omit"):
        raise ValueError("VREPORT_CHAT_TOKEN_FIELD 配置无效")
    return name


def endpoint_id(provider):
    # Compare the configured route on resume without persisting a private URL or key.
    if provider != CHAT:
        return None
    return blake2s(chat_url().encode(), digest_size=16).hexdigest()


def credential(provider=None):
    name = provider_name(provider)
    if name == CODEX:
        login()
        return "codex-chatgpt"
    if name == CHAT:
        chat_url()
        chat_limit()
    env = {
        RESPONSES: "OPENAI_API_KEY",
        CHAT: "VREPORT_CHAT_API_KEY",
        DEEPSEEK: "DEEPSEEK_API_KEY",
        GEMINI: "GEMINI_API_KEY",
    }[name]
    if not scope.get(env):
        raise ValueError(f"缺少 {env}")
    auth_headers(scope.get(env))
    return env


def next_strategy(value=None):
    choice = os.getenv("VREPORT_NEXT_STRATEGY", "agent") if value is None else value
    if choice not in ("agent", "workflow"):
        raise ValueError("VREPORT_NEXT_STRATEGY 仅支持 agent 或 workflow")
    return choice


def video_transport():
    mode = os.getenv("VREPORT_VIDEO_TRANSPORT", "websocket")
    if mode not in ("websocket", "http"):
        raise ValueError("VREPORT_VIDEO_TRANSPORT 仅支持 websocket 或 http")
    return mode


def video_execution():
    mode = os.getenv("VREPORT_VIDEO_EXECUTION", "server")
    if mode not in ("server", "client"):
        raise ValueError("VREPORT_VIDEO_EXECUTION 仅支持 server 或 client")
    return mode


def max_calls():
    try:
        limit = int(os.getenv("VREPORT_MAX_CALLS", str(DEFAULT_MAX_CALLS)))
    except ValueError:
        raise ValueError("VREPORT_MAX_CALLS 需要整数") from None
    if not 1 <= limit <= 6:
        raise ValueError("VREPORT_MAX_CALLS 范围为 1 到 6")
    return limit


def settings(*, terms=False, verify=False, public=False, provider=None):
    if public and verify:
        raise ValueError("Public 暂不接受媒体插件")
    strategy = next_strategy()
    options = dict(
        strategy=strategy,
        terms=bool(terms or (verify and strategy == "workflow")),
        verify=bool(verify),
        public=public,
        max_calls=max_calls(),
    )
    if scope.reference():
        options["route_ref"] = scope.reference()
    if provider == CHAT:
        options.update(endpoint_id=endpoint_id(provider), token_field=chat_limit())
    return options



def standby_settings():
    """Isolate a dedicated text failover from regular Chat routes and prices."""
    return {
        "VREPORT_CHAT_BASE_URL": scope.get("VREPORT_STANDBY_BASE_URL", ""),
        "VREPORT_CHAT_API_KEY": scope.get("VREPORT_STANDBY_API_KEY", ""),
        "VREPORT_CHAT_TOKEN_FIELD": "max_tokens",
        "VREPORT_CHAT_CATALOG": "",
        "VREPORT_CHAT_IMAGE_MODELS": "",
        "VREPORT_CHAT_METADATA": "",
        "VREPORT_CHAT_RATES": scope.get("VREPORT_STANDBY_RATES", ""),
    }


def standby_route():
    """Freeze the non-secret part of an explicitly enabled Responses → Chat route."""
    if scope.get("VREPORT_STANDBY_ENABLED") != "1":
        return None
    model = scope.get("VREPORT_STANDBY_MODEL", "")
    with scope.bind(standby_settings()):
        credential(CHAT)
        spec = selection(model, "low", provider=CHAT, defaults=False)
        return dict(**spec, endpoint_id=endpoint_id(CHAT))
