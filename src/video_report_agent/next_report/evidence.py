"""Time-aligned source records. Observations supplement, never patch, the transcript."""

import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

UNIT = re.compile(r"\[(unit-\d+) \| (\d+(?:\.\d{1,3})?)–(\d+(?:\.\d{1,3})?)s\] (.+)")
LINE = Annotated[str, Field(min_length=1, pattern=r"^[^\r\n]+$")]
CHANNELS = {"audio": "听到", "screen": "画面", "subtitle": "字幕", "media": "取材记录"}


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    id: str = Field(pattern=r"^av-[a-zA-Z0-9_-]+$")
    unit_id: str = Field(pattern=r"^unit-\d+$")
    quote: LINE
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    channel: Literal["audio", "screen", "subtitle", "media"]
    status: Literal["observed", "uncertain"]
    text: LINE
    conflicts_with: str | None = None


def _ms(seconds: str) -> int:
    whole, _, fraction = seconds.partition(".")
    return int(whole) * 1000 + int(fraction.ljust(3, "0"))


class Evidence:
    def __init__(self, transcript: str, observations: str = "[]"):
        self.original_duration: float | None = None
        self.header = []
        self.units = {}
        self.observations = {}
        self.by_unit = {}
        self.transcript = transcript
        for index, line in enumerate(transcript.splitlines(), 1):
            match = UNIT.fullmatch(line)
            if not match:
                if not line.strip():
                    continue
                if not self.units and not line.startswith("["):
                    self.header.append(line)
                    continue
                raise ValueError(f"第 {index} 行不符合 Core 转写格式")
            uid, start, end, text = match.groups()
            a, b = _ms(start), _ms(end)
            if uid in self.units or b <= a or not text.strip():
                raise ValueError(f"转写编号重复、时间无效或正文为空，见 {uid}")
            self.units[uid] = dict(id=uid, start_ms=a, end_ms=b, text=text)
        if not self.units:
            raise ValueError("需要包含时间和 unit 编号的 Core transcript.md")

        for obs in TypeAdapter(list[Observation]).validate_json(observations):
            unit = self.units.get(obs.unit_id)
            if obs.id in self.observations:
                raise ValueError(f"音画编号重复，见 {obs.id}")
            if not unit or obs.quote not in unit["text"]:
                raise ValueError(f"音画锚点与转写不匹配，见 {obs.id}")
            if max(unit["start_ms"], obs.start_ms) >= min(unit["end_ms"], obs.end_ms):
                raise ValueError(f"音画时间与锚点不相交，见 {obs.id}")
            self.observations[obs.id] = obs
            self.by_unit.setdefault(obs.unit_id, []).append(obs)
        for obs in self.observations.values():
            other = obs.conflicts_with
            if other is not None and (other == obs.id or (
                other not in self.units and other not in self.observations
            )):
                raise ValueError(f"冲突指向无效，见 {obs.id}")

    @staticmethod
    def writing_rules(*, standard=False, original=False, chronological=False) -> str:
        if standard and original and chronological:
            rules = Path(__file__).with_name("chronological.txt").read_text().strip()
        else:
            rules = Path(__file__).with_name("writing.txt").read_text()
            if standard:
                # Standard supplies its own HTML contract.
                rules = rules.rsplit("\n\n", 1)[0]
        if standard:
            mode = "light.txt" if original else "standard.txt"
            format_rules = Path(__file__).with_name(mode).read_text()
            if original:
                if chronological:
                    # Omit the thematic introduction for chronological reading.
                    format_rules = format_rules.split("\n\n", 1)[1]
                    lead = "交代全片范围"
                else:
                    lead = "写出具体发现和意义。逐项对照时改为交代范围，答案留在各项内"
                format_rules = format_rules.format(lead=lead)
            rules += "\n\n" + format_rules
        if original:
            rules += (
                "回读导语和各节，检查相邻句里重复的“我”。主语清楚时直接接动作或结果，"
                "如“我想试试续航，跑完一圈，我用了半格电”改成“想试试续航，跑完一圈用了半格电”。"
                "保留个人感受的范围和语气，不把体验写成定论。"
            )
            if not standard:
                rules += (
                    "以短段落为主，按内容选用轻量结构。同一口径多项比较用有表头的 table。"
                    "两种做法、立场或前后变化可用 dl 对照，每项写成"
                    '<div data-source-units="秒数"><dt>短标签</dt><dd>差异与条件</dd></div>。'
                    "有先后依赖的操作用 ol，每个 li 写清动作和判断信号。"
                    "每个表格数据行、对照项或步骤各自绑定依据。已经说清的内容不在段落里重复。"
                )
        return rules

    def prompt(self) -> str:
        return self.writing_rules() + "\n" + self.material()

    def material(self) -> str:
        """The exact source portion, independent of later writing rule changes."""
        if not self.observations:
            return "来源材料\n" + self.transcript
        lines = ["来源材料（unit 是转写，av 是局部音画记录，二者可分别引用）"]
        for line in self.transcript.splitlines():
            lines.append(line)
            match = UNIT.fullmatch(line)
            if match:
                for obs in self.by_unit.get(match[1], []):
                    status = "存疑" if obs.status == "uncertain" else "观察"
                    if obs.channel == "media":
                        status = "仅记录发送范围"
                    if obs.conflicts_with:
                        status += f"，与 {obs.conflicts_with} 冲突"
                    lines.append(
                        f"[{obs.id} | {obs.start_ms/1000:.3f}–{obs.end_ms/1000:.3f}s"
                        f" | {CHANNELS[obs.channel]}·{status}] {obs.text}"
                    )
        return "\n".join(lines)

    def records(self) -> list[dict]:
        rows = []
        for unit in self.units.values():
            rows.append(unit)
            for obs in self.by_unit.get(unit["id"], []):
                rows.append({**obs.model_dump(exclude_none=True), "channel": CHANNELS[obs.channel]})
        return rows
