"""Model-independent protocol adaptation and per-call budgets."""

import os

from ..api_auth import auth_headers
from . import models, scope
from .codex import login
from .models import BUDGETS, CHAT, CODEX, DEEPSEEK, PATHS, RESPONSES
from .models import GEMINI as GEMINI
from .models import PROVIDERS as PROVIDERS

DEFAULT_MAX_CALLS = 6


def runtime():
    name = os.getenv("VREPORT_RUNTIME", "pi")
    if name not in ("pi", "next"):
        raise ValueError("VREPORT_RUNTIME 仅支持 pi 或 next")
    return name


def profile(provider=None, model=None):
    route = scope.current()
    if route:
        for row in (route.primary, route.fallback):
            if row and provider in (None, row.provider) and model in (None, row.model):
                return row
        raise ValueError("请求与已绑定的模型不符")
    if model is None:
        row = models.named()
        if provider in (None, row.provider):
            return row.resolved()
    else:
        rows = [r for r in models.read().values() if r.provider == provider and r.model == model]
        if len(rows) == 1:
            return rows[0].resolved()
    raise ValueError("请通过别名明确选择 models.json 中的模型")


def levels(provider, model=None):
    return profile(provider, model).levels


def selection(model=None, thinking=None, *, provider=None, defaults=True):
    if not scope.current() and defaults and (not provider or not model):
        row = models.named(model)
        if provider and row.provider != provider:
            raise ValueError("协议与所选模型不符")
    else:
        row = profile(provider, model)
    return row.selection(thinking)


def call_options(provider, model, effort, name, *, brief=False, strategy="agent", limit=None):
    stage = name.removesuffix("-backup").removesuffix("-standby")
    if stage.startswith("turn-") or stage in ("write", "repair"):
        stage = "brief" if brief else "standard" if strategy == "agent" else "workflow"
    row = profile(provider, model)
    effort = row.stage_efforts.get(stage, effort)
    budget = BUDGETS.get(stage, BUDGETS["workflow"])
    if stage in ("standard", "workflow"):
        budget = row.max_output_tokens or budget
    requested = limit if limit is not None else row.budgets.get(stage, budget)
    return effort, min(
        requested, row.max_output_tokens or requested, row.context_window or requested
    )


def chat_options(provider, model):
    row = profile(provider, model)
    return dict(
        token_field=row.token_field,
        thinking_enabled=row.thinking,
        stream=row.stream if row.stream is not None else provider == CHAT,
        thinking_format=row.thinking_format
        or ("thinking" if provider == DEEPSEEK else "reasoning_effort"),
    )


def sends_limit(provider, model):
    return provider != CODEX and profile(provider, model).token_field != "omit"


def describe(provider, model, thinking):
    row = profile(provider, model)
    calls = {stage: call_options(provider, model, thinking, stage) for stage in BUDGETS}
    data = dict(
        model=model,
        inputs=row.inputs,
        efforts=row.levels,
        thinking=thinking,
        context=row.context_window,
        max_input=row.max_input_tokens,
        max_output=row.max_output_tokens,
        reasoning=row.thinking,
        explicit_cache=row.explicit_cache,
        native_video="video" in row.inputs,
        sends_limit=sends_limit(provider, model),
        search_usd=row.search_usd,
        budgets={k: v[1] for k, v in calls.items()},
        stage_efforts={k: v[0] for k, v in calls.items()},
        usd_per_million=quote(provider, model)["usd_per_million"],
    )
    if provider in (CHAT, DEEPSEEK):
        data.update(chat_options(provider, model))
    return data


def quote(provider, model):
    from .catalog import RATE_KEYS

    row = profile(provider, model)
    manual = row.rates is not None
    rates = dict(zip(RATE_KEYS, row.rates, strict=False)) if manual else row.pricing
    return dict(
        model=model,
        catalog=None,
        updated=None,
        rate_source="operator" if manual else "gateway",
        usd_per_million=rates,
    )


def media_capable(provider, model):
    return bool({"video", "image"}.intersection(profile(provider, model).inputs))


def native_capable(provider, model):
    return "video" in profile(provider, model).inputs


def original_capable(provider, model):
    return provider in (CODEX, RESPONSES) and native_capable(provider, model)


def explicit_cache(provider, model):
    return profile(provider, model).explicit_cache


def image_capable(provider, model):
    return "image" in profile(provider, model).inputs


def base_url(provider):
    return profile(provider).url()


def endpoint(provider):
    return base_url(provider) + PATHS[provider]


def credential(provider=None, model=None):
    row = profile(provider, model)
    if row.provider == CODEX:
        login()
        return "codex-chatgpt"
    if not row.api_key:
        raise ValueError("缺少模型 API Key")
    auth_headers(row.api_key)
    return row.api_key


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
    row = profile(provider, model)
    route = scope.current() or models.Route(primary=row)
    if fallback and (
        not route.fallback or route.fallback.selection(fallback.get("thinking")) != fallback
    ):
        raise ValueError("备用模型必须由任务绑定")
    options["route_ref"] = route.reference()
    options["profile_refs"] = {k: v.reference() for k, v in route if v is not None}
    return options


def standby_settings():
    route = scope.current()
    if not route or not route.standby or route.standby.provider != CHAT:
        raise ValueError("备用渠道不可用")
    return route.standby


def standby_route():
    route = scope.current()
    if not route or not route.standby:
        return None
    with scope.bind(standby_settings()):
        credential(CHAT)
        return profile().selection()
