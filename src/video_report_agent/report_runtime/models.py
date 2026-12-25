"""One typed record per alias. No model names or provider credentials are built in."""

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

CODEX = "openai-codex"
RESPONSES = "openai-responses"
CHAT = "openai-chat"
DEEPSEEK = "deepseek"
GEMINI = "gemini"
PATHS = {
    RESPONSES: "/responses",
    CHAT: "/chat/completions",
    DEEPSEEK: "/chat/completions",
    GEMINI: "/models",
}
PROVIDERS = (CODEX, *PATHS)
# Protocol capabilities, not a list of supported models.
LEVELS = {
    CODEX: ("low", "medium", "high"),
    RESPONSES: ("none", "low", "medium", "high", "xhigh"),
    CHAT: ("none", "minimal", "low", "medium", "high", "xhigh"),
    DEEPSEEK: ("none", "low", "high", "max"),
    GEMINI: (),
}
BUDGETS = dict(
    standard=6000,
    brief=6000,
    workflow=6000,
    bookmark=4000,
    select=900,
    verify=1400,
    diagram=5000,
    check=4096,
    style=2000,
    **{"term-search": 1200},
)
Tokens = Annotated[int, Field(gt=0, le=2**53 - 1)]
Effort = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
Rate = Annotated[float, Field(ge=0)]


def valid_rate(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _validate_price(row):
    if not isinstance(row, dict) or not all(valid_rate(row.get(k)) for k in ("input", "output")):
        raise ValueError("单价需提供有效的输入和输出价")
    for key in ("cache_read", "cache_write", "cache_write_12h", "input_audio", "reasoning"):
        if key in row and not valid_rate(row[key]):
            raise ValueError("无效的模型单价")
    if "weekday_peak_utc" in row:
        peak = row["weekday_peak_utc"]
        if not (
            isinstance(peak, dict)
            and valid_rate(peak.get("factor"))
            and isinstance(peak.get("hours"), list)
            and all(
                isinstance(pair, list)
                and len(pair) == 2
                and all(type(h) is int for h in pair)
                and 0 <= pair[0] < pair[1] <= 24
                for pair in peak["hours"]
            )
        ):
            raise ValueError("分时费率无效")


def validate_pricing(pricing):
    if not pricing:
        return
    _validate_price(pricing)
    if "context_over_200k" in pricing:
        _validate_price(pricing["context_over_200k"])
    tiers = pricing.get("tiers", [])
    if not isinstance(tiers, list):
        raise ValueError("报价分档无效")
    for row in tiers:
        _validate_price(row)
        rule = row.get("tier")
        if not (
            isinstance(rule, dict)
            and rule.get("type") == "context"
            and type(rule.get("size")) is int
            and rule["size"] > 0
        ):
            raise ValueError("报价分档无效")


class Profile(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, hide_input_in_errors=True
    )
    provider: str
    model: str = Field(min_length=1, max_length=180)
    base_url: str = Field(default="", repr=False)
    api_key: str = Field(default="", repr=False)
    api_key_env: str = Field(default="", repr=False)
    allow_http: bool = False
    effort: Effort | None = None
    thinking: bool | None = None
    efforts: list[Effort] | None = None
    context_window: Tokens | None = None
    max_input_tokens: Tokens | None = None
    max_output_tokens: Tokens | None = None
    inputs: list[Literal["text", "image", "audio", "video"]] = Field(
        default_factory=lambda: ["text"]
    )
    explicit_cache: bool = False
    budgets: dict[str, Tokens] = Field(default_factory=dict)
    stage_efforts: dict[str, Effort] = Field(default_factory=dict)
    token_field: Literal["max_tokens", "max_completion_tokens", "omit"] = "max_tokens"
    thinking_format: Literal["reasoning_effort", "thinking", "omit"] | None = None
    stream: bool | None = None
    search_usd: Rate | None = None
    rates: list[Rate] | None = Field(default=None, min_length=3, max_length=4)
    pricing: dict = Field(default_factory=dict)
    # Presentation data is opaque to the author.
    name: str = ""
    icon: str = ""
    caption: str = ""
    multiplier: float = Field(default=1.0, gt=0, le=(2**53 - 1) // 300)
    original_multiplier: float | None = Field(default=None, gt=0, le=(2**53 - 1) // 300)
    backup_only: bool = False

    @model_validator(mode="after")
    def validate_record(self):
        validate_pricing(self.pricing)
        if (
            self.provider not in PROVIDERS
            or self.model.strip() != self.model
            or not self.model.isprintable()
        ):
            raise ValueError("模型或协议无效")
        if self.provider == GEMINI and not re.fullmatch(r"[a-zA-Z0-9._-]+", self.model):
            raise ValueError("无效 Gemini 模型名")
        if self.provider == CODEX:
            if self.api_key or self.api_key_env or self.base_url:
                raise ValueError("订阅只使用本机登录")
        else:
            self.url()
        if self.api_key_env and (
            self.api_key or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,99}", self.api_key_env)
        ):
            raise ValueError("密钥引用无效")
        if "text" not in self.inputs or len(set(self.inputs)) != len(self.inputs):
            raise ValueError("输入需要 text 且不能重复")
        if ("audio" in self.inputs) != ("video" in self.inputs):
            raise ValueError("音视频能力必须同时配置")
        if self.provider in (CHAT, DEEPSEEK) and "audio" in self.inputs:
            raise ValueError("Chat 不支持原生音视频")
        if self.provider not in (CHAT, DEEPSEEK) and (
            self.stream is not None or self.thinking_format or self.token_field != "max_tokens"
        ):
            raise ValueError("该协议不支持 Chat 请求设置")
        if self.explicit_cache and self.provider != RESPONSES:
            raise ValueError("显式缓存需要 Responses")
        if (self.budgets.keys() | self.stage_efforts.keys()) - BUDGETS.keys():
            raise ValueError("未知生成阶段")
        if self.efforts is not None and (
            "default" in self.efforts or len(set(self.efforts)) != len(self.efforts)
        ):
            raise ValueError("档位列表无效")
        if not self.levels or any(
            e not in self.levels for e in [self.default_effort, *self.stage_efforts.values()]
        ):
            raise ValueError("配置的思考档位不可用")
        if self.thinking is True and self.default_effort == "none":
            raise ValueError("思考开关与档位冲突")
        if self.api_key and (
            self.api_key.strip() != self.api_key or not self.api_key.isprintable()
        ):
            raise ValueError("密钥格式无效")
        return self

    @property
    def levels(self):
        options = LEVELS[self.provider] if self.efforts is None else self.efforts
        if self.provider == CODEX:
            return tuple(e for e in options if e != "none") if self.thinking is not False else ()
        if self.thinking_format == "omit":
            return ("default",)
        if self.thinking is False:
            return ("none",) if "none" in options else ("default",)
        return ("default", *options)

    @property
    def default_effort(self):
        return self.effort or (self.levels[0] if self.levels else None)

    def url(self):
        base = self.base_url.strip().rstrip("/")
        parsed = urlsplit(base)
        local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or "\\" in base
            or parsed.port == 0
            or any(c.isspace() for c in base)
            or not base.isprintable()
            or not (
                parsed.scheme == "https"
                or parsed.scheme == "http"
                and (local or self.provider == CHAT and self.allow_http)
            )
        ):
            raise ValueError("接口需 HTTPS，远程 HTTP 仅限明确授权的兼容地址")
        return base.removesuffix(PATHS[self.provider])

    def resolved(self):
        if not self.api_key_env:
            return self
        return self.model_copy(
            update={"api_key": os.getenv(self.api_key_env, ""), "api_key_env": ""}
        )

    def selection(self, effort=None):
        value = self.default_effort if effort is None else effort
        if value not in self.levels:
            raise ValueError("所选模型不支持该思考档位")
        return dict(provider=self.provider, model=self.model, thinking=value)

    def reference(self):
        return Route(primary=self).reference()


class Route(BaseModel):
    """Sent privately to a worker, never persisted in report metadata."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    primary: Profile
    fallback: Profile | None = None
    standby: Profile | None = None

    @model_validator(mode="after")
    def same_transport(self):
        if self.fallback:
            a, b = self.primary.resolved(), self.fallback.resolved()
            if (a.provider, a.base_url, a.api_key) != (
                b.provider,
                b.base_url,
                b.api_key,
            ) or a.model == b.model:
                raise ValueError("同渠道备用必须使用同一接口、凭据和不同型号")
        return self

    def resolved(self):
        return Route(**{k: v.resolved() for k, v in self if v is not None})

    def reference(self):
        raw = json.dumps(self.resolved().model_dump(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode()).hexdigest()


def path():
    return Path(os.getenv("VREPORT_MODELS_FILE") or "config/next/models.json")


def parse(raw):
    try:

        def unique(pairs):
            data = dict(pairs)
            if len(data) != len(pairs):
                raise ValueError
            return data

        data = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(data, dict) or any(
            not re.fullmatch(r"[\w .-]{1,64}", k) or k.strip() != k for k in data
        ):
            raise ValueError
        return {k: Profile.model_validate(row) for k, row in data.items()}
    except (ValidationError, ValueError, TypeError):
        raise ValueError("models.json 格式错误，请检查别名和模型参数") from None


def read():
    try:
        return parse(path().read_bytes())
    except OSError:
        raise ValueError("无法读取 Next models.json") from None


def named(alias=None):
    key = alias or os.getenv("VREPORT_MODEL")
    if not key or not (profile := read().get(key)):
        raise ValueError("请在 models.json 中配置模型别名并用 --model 或 VREPORT_MODEL 选择")
    if profile.backup_only:
        raise ValueError("仅备用模型不能用于主请求")
    return profile
