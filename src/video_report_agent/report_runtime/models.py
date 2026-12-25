"""Trusted model settings shared by the CLI, job workers and operator profiles."""

import json
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from . import scope

DEFAULTS = json.loads(Path(__file__).with_name("model-defaults.json").read_text())
PROTOCOLS = DEFAULTS["providers"]
KEYS = {p: v["key_env"] for p, v in PROTOCOLS.items() if "key_env" in v}
Tokens = Annotated[int, Field(gt=0, le=2**53 - 1)]
Effort = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]


class Options(BaseModel):
    """Operator overrides only. Never populated from remote model discovery."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    context: Tokens | None = None
    max_input: Tokens | None = None
    max_output: Tokens | None = None
    inputs: list[Literal["text", "image", "audio", "video"]] | None = None
    reasoning: bool | None = None
    efforts: list[Effort] | None = None
    thinking: Effort | None = None
    native_video: bool | None = None
    explicit_cache: bool | None = None
    budgets: dict[str, Tokens] = Field(default_factory=dict)
    stage_efforts: dict[str, Effort] = Field(default_factory=dict)
    token_field: Literal["max_tokens", "max_completion_tokens", "omit"] | None = None
    thinking_format: Literal["reasoning_effort", "thinking", "omit"] | None = None
    stream: bool | None = None
    search_usd: Annotated[float, Field(ge=0)] | None = None
    rates: list[Annotated[float, Field(ge=0)]] | None = Field(
        default=None, min_length=3, max_length=4
    )

    @model_validator(mode="after")
    def consistent(self):
        if self.inputs is not None and (
            "text" not in self.inputs or len(set(self.inputs)) != len(self.inputs)
        ):
            raise ValueError("输入需要 text 且不能重复")
        if self.efforts is not None and (
            "default" in self.efforts or len(set(self.efforts)) != len(self.efforts)
        ):
            raise ValueError("思考档位无效")
        if self.reasoning is False and self.efforts:
            raise ValueError("未开启推理")
        if (self.budgets.keys() | self.stage_efforts.keys()) - DEFAULTS["budgets"].keys():
            raise ValueError("未知模型调用阶段")
        return self


def configured(provider):
    raw = scope.get("VREPORT_MODEL_CONFIG")
    if not raw:
        return {}
    return _configured(raw, provider)


@lru_cache(maxsize=32)
def _configured(raw, provider):
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.keys() - PROTOCOLS.keys():
            raise ValueError
        rows = data.get(provider, {})
        if not isinstance(rows, dict) or any(not k.strip() for k in rows):
            raise ValueError
        return {k: Options.model_validate(v) for k, v in rows.items()}
    except (ValidationError, ValueError, TypeError):
        raise ValueError("VREPORT_MODEL_CONFIG 的模型参数无效") from None


def builtin(provider):
    return DEFAULTS.get(PROTOCOLS.get(provider, {}).get("models"), {})


def presets(provider, model):
    protocol = PROTOCOLS.get(provider, {})
    if model in builtin(provider):
        return {**protocol.get("model_defaults", {}), **builtin(provider)[model]}
    for row in protocol.get("presets", []):
        if any(fnmatchcase(model.lower(), pattern) for pattern in row["ids"]):
            return row
    return {}


def options(provider, model):
    opt = configured(provider).get(model) or Options()
    if provider not in ("openai-chat", "deepseek") and (
        opt.token_field or opt.thinking_format or opt.stream is not None
    ):
        raise ValueError("仅 Chat 协议支持自定义请求字段和流式开关")
    if opt.explicit_cache and provider != "openai-responses":
        raise ValueError("显式缓存仅支持 Responses")
    if provider in ("openai-chat", "deepseek") and (
        opt.native_video or {"audio", "video"}.intersection(opt.inputs or [])
    ):
        raise ValueError("Chat 不支持音视频")
    if opt.inputs is not None and (
        ("audio" in opt.inputs) != ("video" in opt.inputs)
        or opt.native_video is not None
        and opt.native_video != ("video" in opt.inputs)
    ):
        raise ValueError("原生音视频能力与输入类型不一致")
    if provider == "openai-codex" and opt.efforts is not None and not set(opt.efforts) - {"none"}:
        raise ValueError("订阅需要可用的思考档位")
    return opt
