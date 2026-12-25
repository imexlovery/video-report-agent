"""Resolve a logical route without inspecting unrelated credentials or loading Pi."""

import json
import os
import re
from hashlib import blake2s
from pathlib import Path
from urllib.parse import urlsplit

from ..report_eval.direct import auth_headers
from . import models, scope
from .catalog import info
from .codex import login
from .models import DEFAULTS, KEYS, PROTOCOLS

DEFAULT_MAX_CALLS = 6
CODEX = "openai-codex"
RESPONSES = "openai-responses"
CHAT = "openai-chat"
DEEPSEEK = "deepseek"
GEMINI = "gemini"
PROVIDERS = tuple(PROTOCOLS)
MODELS = tuple(models.builtin(CODEX))
# Compatibility export for existing embedders. Runtime decisions use the resolved profile.
ASTRA = next(k for k, v in models.builtin(CODEX).items() if v.get("native_video"))


def model_ids(provider):
    return tuple(dict.fromkeys([*models.builtin(provider), *models.configured(provider)]))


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
    override = models.options(provider, model)
    if override.reasoning is False or override.thinking_format == "omit":
        if provider == CODEX:
            raise ValueError("订阅需要显式思考档位")
        return ("default",)
    if override.efforts is not None:
        options = override.efforts
    elif provider == CODEX:
        options = _codex_levels(model) or options
    choices = tuple(
        dict.fromkeys(
            v
            for v in options
            if isinstance(v, str) and v != "default" and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", v)
        )
    )
    fallback = tuple(PROTOCOLS[provider]["efforts"])
    if provider == CODEX:
        return tuple(v for v in choices if v != "none") or fallback
    if override.efforts is not None or choices:
        extra = ("none",) if provider == DEEPSEEK and override.efforts is None else ()
        return tuple(dict.fromkeys(("default", *extra, *choices)))
    if profile.get("reasoning") is False:
        return ("default",)
    return ("default", *fallback)


def call_options(provider, model, effort, name, *, brief=False, strategy="agent", limit=None):
    """Resolve again on each attempt, including switches to a different model or route."""
    stage = name.removesuffix("-backup").removesuffix("-standby")
    if stage.startswith("turn-") or stage in ("write", "repair"):
        stage = "brief" if brief else "standard" if strategy == "agent" else "workflow"
    if stage not in DEFAULTS["budgets"]:
        stage = "workflow"
    policy = models.options(provider, model)
    protocol = PROTOCOLS[provider]
    if stage in policy.stage_efforts:
        effort = policy.stage_efforts[stage]
    else:
        changes = DEFAULTS["stage_efforts"].get(stage, {})
        target = changes.get(effort, changes.get("*"))
        if target and target in levels(provider, model):
            effort = target
    budget = DEFAULTS["budgets"][stage]
    if stage == "standard":
        budget = models.presets(provider, model).get("standard", protocol.get("standard", budget))
    if stage in ("standard", "workflow"):
        budget = info(provider, model).get("configured_output") or budget
    budget = protocol.get("effort_budgets", {}).get(stage, {}).get(effort, budget)
    requested = limit if limit is not None else policy.budgets.get(stage, budget)
    return effort, capped_output(provider, model, requested)


def capped_output(provider, model, limit):
    profile = info(provider, model)
    for key in ("max_output", "context"):
        cap = profile.get(key)
        if type(cap) is int and cap > 0:
            limit = min(limit, cap)
    return limit


def chat_options(provider, model, token_field=None):
    policy = models.options(provider, model)
    protocol = PROTOCOLS[provider]
    return dict(
        token_field=policy.token_field
        or token_field
        or (chat_limit() if provider == CHAT else protocol["token_field"]),
        stream=protocol["stream"] if policy.stream is None else policy.stream,
        thinking_format=policy.thinking_format or protocol["thinking_format"],
    )


def sends_limit(provider, model):
    if provider in (CHAT, DEEPSEEK):
        return chat_options(provider, model)["token_field"] != "omit"
    return provider != CODEX


def describe(provider, model, thinking):
    """The same resolved budgets used on the wire, without credentials or URLs."""
    profile = info(provider, model)
    calls = {stage: call_options(provider, model, thinking, stage) for stage in DEFAULTS["budgets"]}
    profile.update(
        thinking=thinking,
        efforts=levels(provider, model),
        budgets={k: v[1] for k, v in calls.items()},
        stage_efforts={k: v[0] for k, v in calls.items()},
        explicit_cache=explicit_cache(provider, model),
        native_video=native_capable(provider, model),
    )
    if provider in (CHAT, DEEPSEEK):
        profile.update(chat_options(provider, model))
    if provider == RESPONSES:
        profile["search_usd"] = search_price(provider, model)
    profile["sends_limit"] = sends_limit(provider, model)
    return profile


def media_capable(provider, model):
    return native_capable(provider, model) or image_capable(provider, model)


def native_capable(provider, model):
    policy = models.options(provider, model)
    if policy.native_video is not None:
        return policy.native_video
    if policy.inputs is not None or provider == GEMINI:
        return {"audio", "video"}.issubset(info(provider, model)["inputs"])
    return bool(models.presets(provider, model).get("native_video"))


def original_capable(provider, model):
    return provider in (CODEX, RESPONSES) and native_capable(provider, model)


def explicit_cache(provider, model):
    option = models.options(provider, model).explicit_cache
    if option is not None:
        return option
    return bool(models.presets(provider, model).get("explicit_cache"))


def image_capable(provider, model):
    return "image" in info(provider, model)["inputs"]


def selection(model=None, thinking=None, *, provider=None, defaults=True):
    provider = provider_name(provider)
    if defaults and model is None:
        model = os.getenv("VREPORT_MODEL") or None
    if defaults and thinking is None:
        thinking = os.getenv("VREPORT_THINKING") or None
    if model is None:
        model = PROTOCOLS[provider].get("model")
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
    if provider == CODEX and model not in model_ids(provider):
        raise ValueError("Codex 未配置该模型")
    available = levels(provider, model)
    policy = models.options(provider, model)
    if any(v not in available for v in policy.stage_efforts.values()):
        raise ValueError("阶段思考档位不可用")
    if thinking is None:
        thinking = policy.thinking
    if thinking is None:
        thinking = models.presets(provider, model).get("thinking", "default")
        if thinking not in available:
            thinking = available[0]
    if thinking not in available:
        raise ValueError("所选 Provider 不支持该思考档位")
    return dict(provider=provider, model=model, thinking=thinking)


def base_url(provider):
    protocol = PROTOCOLS[provider]
    base = (scope.get(protocol["url_env"]) or protocol.get("base_url", "")).strip().rstrip("/")
    try:
        url = urlsplit(base)
        host = url.hostname
        port = url.port
    except ValueError:
        raise ValueError("模型接口地址无效") from None
    local = host in ("localhost", "127.0.0.1", "::1")
    allowed_http_base = scope.get("VREPORT_CHAT_HTTP_BASE_URL", "").strip().rstrip("/")
    allow_http = local or (provider == CHAT and base == allowed_http_base)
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
        or (url.scheme != "https" and not (url.scheme == "http" and allow_http))
    ):
        raise ValueError("请使用有效的模型接口地址。远程 HTTP 需显式指定允许的基址")
    return base.removesuffix(protocol["path"])


def endpoint(provider):
    return base_url(provider) + PROTOCOLS[provider]["path"]


def chat_url():
    return endpoint(CHAT)


def chat_limit():
    name = scope.get("VREPORT_CHAT_TOKEN_FIELD") or PROTOCOLS[CHAT]["token_field"]
    if name not in ("max_tokens", "max_completion_tokens", "omit"):
        raise ValueError("VREPORT_CHAT_TOKEN_FIELD 配置无效")
    return name


def endpoint_id(provider):
    # Compare the configured route on resume without persisting a private URL or key.
    if provider == CODEX:
        return None
    return blake2s(endpoint(provider).encode(), digest_size=16).hexdigest()


def credential(provider=None):
    name = provider_name(provider)
    if name == CODEX:
        login()
        return "codex-chatgpt"
    if name == CHAT:
        chat_url()
        chat_limit()
    else:
        base_url(name)
    env = KEYS[name]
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


def settings(*, terms=False, verify=False, public=False, provider=None, model=None, fallback=None):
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
        options["token_field"] = chat_limit()
    if provider and (provider == CHAT or custom_endpoint(provider)):
        options["endpoint_id"] = endpoint_id(provider)
    if provider and (ref := model_config_ref(provider, model, fallback)):
        options["model_config_ref"] = ref
    return options


def custom_endpoint(provider):
    return provider in KEYS and base_url(provider) != PROTOCOLS[provider].get("base_url")


def search_price(provider, model):
    explicit = models.options(provider, model).search_usd
    if explicit is not None or custom_endpoint(provider):
        return explicit
    return PROTOCOLS[provider].get("search_usd")


def model_config_json(provider, model, fallback=None):
    wanted = {model, (fallback or {}).get("model")}
    selected = {
        k: v.model_dump(exclude_defaults=True)
        for k, v in models.configured(provider).items()
        if k in wanted
    }
    return json.dumps({provider: selected}, sort_keys=True) if selected else ""


def model_config_ref(provider, model, fallback=None):
    raw = model_config_json(provider, model, fallback)
    return blake2s(raw.encode(), digest_size=16).hexdigest() if raw else None


def standby_settings():
    """Isolate a dedicated text failover from regular Chat routes and prices."""
    return {
        "VREPORT_CHAT_BASE_URL": scope.get("VREPORT_STANDBY_BASE_URL", ""),
        "VREPORT_CHAT_API_KEY": scope.get("VREPORT_STANDBY_API_KEY", ""),
        "VREPORT_CHAT_TOKEN_FIELD": scope.get("VREPORT_STANDBY_TOKEN_FIELD")
        or DEFAULTS["standby"]["token_field"],
        "VREPORT_MODEL_CONFIG": scope.get("VREPORT_STANDBY_MODEL_CONFIG", ""),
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
        thinking = scope.get("VREPORT_STANDBY_THINKING") or models.options(CHAT, model).thinking
        default = DEFAULTS["standby"]["thinking"]
        if thinking is None and default in levels(CHAT, model):
            thinking = default
        spec = selection(model, thinking, provider=CHAT, defaults=False)
        route = dict(**spec, endpoint_id=endpoint_id(CHAT))
        if chat_limit() != DEFAULTS["standby"]["token_field"]:
            route["token_field"] = chat_limit()
        if ref := model_config_ref(CHAT, model):
            route["model_config_ref"] = ref
        return route
