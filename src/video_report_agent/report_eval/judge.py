"""Judge contract, source indexing and evidence validation."""

import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ..inspect_report import content_candidates
from ..report_content import _read_video_description
from .browser import figure_shots
from .quality import (
    LABELS,
    WEIGHTS,
    Passage,
    Rating,
    ReaderAnswer,
    apply_readings,
    assess,
    sample_blocks,
)

ROOT = Path(__file__).parent
CHECKS = {
    "fidelity.numbers": "数字、单位、精度、实体与公式。代入复算，区分口述与复算值",
    "fidelity.logic": "逐步比对顺序、因果、否定、范围、等号边界和条件。核对同文不同位置",
    "fidelity.voice": "归属、判断强度及无依据新增的事实、动机或建议",
    "coverage.main": "主要问题、答案、关键依据及决定性限制有无遗漏",
    "depth.why": "有无从依据到结论的必要解释、反直觉结果的具体原因、术语机制",
    "readability.flow": "邻近标题与例子的衔接、指代、重复、跨段跳跃与阅读负担",
    "style.ai": "虚设对立、空泛拔高、写作安排和无依据的免责声明",
    "narration.voice": "多余的旁观者转述，保留必要人物边界",
    "visual.reading": "两视口实际阅读的字号、对比、断行和层级",
    "visual.layout": "两视口的图表、标签、箭头、留白、重叠、裁切或异常拉伸",
}
SOURCE = ("fidelity.", "coverage.", "depth.", "diagram.", "video.")


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def compact(text):
    return "".join(text.split())


def units(text):
    out = {}
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        m = re.fullmatch(r"\[([^\s|\]]+)(?:\s*\|[^\]]*)?\]\s*(.*)", line)
        key, body = (m[1], m[2]) if m else (f"line-{i}", line)
        if key.startswith("ref:"):
            raise ValueError("实际输入不能占用参考来源的 ref: 前缀")
        if key in out:
            raise ValueError(f"重复来源 ID {key}")
        out[key] = body
    return out


def material(run):
    path = run / "transcript.corrected.md"
    if not path.exists():
        path = run / "transcript.md"
    text = path.read_text() if path.exists() else ""
    actual = units(text)
    mode = "standard"
    observations = {}
    if (run / "input.json").is_file():
        mode = load(run / "input.json").get("report_mode", mode)
    elif (run / "draft.txt").is_file() and (run / "result.json").is_file():
        result = load(run / "result.json")
        if isinstance(result, dict) and result.get("report_mode") == "next":
            mode = "next"
            # Evidence attached during reflow was never sent to the writer.
            if result["mode"] == "generate":
                from ..next_report.evidence import Evidence

                path = run / "observations.json"
                records = path.read_text(encoding="utf-8") if path.is_file() else "[]"
                source = Evidence(text, records)
                if len(source.observations) != result["observations"]:
                    raise ValueError("Next 音画记录数量与回执不符")
                prompt = (run / "prompt.txt").read_text(encoding="utf-8")
                if not prompt.endswith("\n" + source.material()):
                    raise ValueError("Next 转写或音画记录与写作输入不符")
                for key, obs in source.observations.items():
                    actual[key] = obs.text
                    observations[key] = obs.model_dump(
                        exclude={"id", "text", "quote"}, exclude_none=True
                    )
    for name in ("visual/observations.jsonl", "visual-observations.jsonl", "ocr.jsonl"):
        if (run / name).is_file():
            for line in (run / name).read_text().splitlines():
                row = json.loads(line)
                key = row.get("frame_id") or row["id"]
                if key.startswith("ref:") or key in actual:
                    raise ValueError(f"重复来源 ID {key}")
                actual[key] = json.dumps(
                    {
                        k: row[k]
                        for k in (
                            "description",
                            "visible_text",
                            "uncertainties",
                            "text",
                            "timestamp_ms",
                        )
                        if k in row
                    },
                    ensure_ascii=False,
                )
    return dict(
        actual=actual,
        description=_read_video_description(run),
        mode=mode,
        transcript=text,
        **({"observations": observations} if observations else {}),
    )


def check_quote(quote, text):
    return bool(compact(quote)) and compact(quote) in compact(text)


def references(case, root):
    facts = case.get("checkpoints", [])
    if not facts:
        return {}, {}
    ref = units((root / case["reference"]).read_text())
    selected = {}
    for item in facts:
        if not item["evidence"] or item["id"] in selected or not item["criterion"].strip():
            raise ValueError("检查点需要独立 ID、要求、来源引文")
        links = {}
        for ev in item["evidence"]:
            key = ev["unit_id"]
            if not check_quote(ev["quote"], ref.get(key, "")):
                raise ValueError(f"检查点引文与冻结来源不符 {key}")
            links["ref:" + key] = ref[key]
        selected[item["id"]] = links
    return selected, {k: v for group in selected.values() for k, v in group.items()}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Citation(Strict):
    id: str
    quote: str


class Finding(Strict):
    check: str
    status: Literal["pass", "fail", "review"]
    severity: Literal["critical", "major", "minor", "none"]
    reason: str
    block: str
    quote: str
    source: list[Citation]
    shot: str
    input_status: Literal["present", "missing", "uncertain", "unknown"]


class Answer(Strict):
    findings: list[Finding]


class FullAnswer(Answer):
    ratings: list[Rating]
    passages: list[Passage]


def request(data, source, case, ref):
    groups, reference = ref
    checks = CHECKS.copy()
    if not source["actual"]:
        checks = {k: v for k, v in checks.items() if not k.startswith(SOURCE)}
    candidates = {}
    blocks = {}
    for key, b in data["blocks"].items():
        block = {
            k: b[k] for k in ("text", "source_units", "source_evidence", "frames") if b.get(k)
        }
        blocks[key] = block
        if key.startswith("g"):
            block["shots"] = figure_shots(data, b)
            text_blocks = [
                (i, x)
                for i, x in data["blocks"].items()
                if i.startswith("b") and x.get("tag") not in ("text", "figcaption")
            ]
            before = [i for i, x in text_blocks if x["y"] < b["y"]]
            after = [i for i, x in text_blocks if x["y"] >= b["y"] + b["height"]]
            block["neighbors"] = before[-1:] + after[:1]
            checks["relation." + key] = "本图与邻文的对应、增量、对象和图注是否清楚且一致"
            if source["actual"]:
                checks["diagram." + key] = "本图相对来源的箭头、模块归属、因果、比例和单位"
        else:
            hits = [c["kind"] for c in content_candidates([b])]
            if re.search(
                "不是.{0,80}而是|并非|不代表|不能据此|下面按|逐段拆解|赋能", compact(b["text"])
            ):
                hits.append("style")
            if hits:
                candidates[key] = hits
    for item in case.get("checkpoints", []):
        checks["video." + item["id"]] = (
            item["criterion"]
            + " 对照 "
            + ",".join(groups[item["id"]])
            + ("。本项仅比较报告与参考，无转写也要按两者判定" if not source["actual"] else "")
        )
    return dict(
        mode=source["mode"],
        checks=checks,
        style_sample=sample_blocks(data["blocks"]),
        actual=source["actual"],
        observations=source.get("observations", {}) if source["actual"] else {},
        description=source["description"],
        notes=data["views"]["desktop"]["notes"],
        reference=reference,
        links={k: list(v) for k, v in groups.items()},
        blocks=blocks,
        candidates=candidates,
        shots=[s["file"] for s in data["shots"]],
    )


def pending(key, reason):
    return dict(
        check=key,
        status="review",
        severity="none",
        reason=reason,
        source=[],
        quote="",
        shot="",
        block="",
        origin="judge",
    )


def validate(f, req, groups):
    k = f.check
    if not f.reason.strip() or (f.status == "fail") == (f.severity == "none"):
        raise ValueError("理由或严重性不符")
    if f.shot and f.shot not in req["shots"]:
        raise ValueError("截图不存在")
    # An omitted point has no verbatim report text. An optional locator
    # identifies the paragraph where it should have appeared.
    omission = f.status == "fail" and k.startswith(("coverage.", "video.")) and not f.quote
    if omission:
        if f.block and (f.block not in req["blocks"] or not f.block.startswith("b")):
            raise ValueError("遗漏位置不存在")
    elif f.block or f.quote:
        if not check_quote(f.quote, req["blocks"].get(f.block, {}).get("text", "")):
            raise ValueError("报告引文或位置不匹配")
    for c in f.source:
        if not check_quote(c.quote, req["actual"].get(c.id, req["reference"].get(c.id, ""))):
            raise ValueError("来源逐字引文不匹配 " + c.id)
    if f.input_status != "unknown" and not k.startswith("video."):
        raise ValueError("仅视频检查可归因实际输入")
    ids = {c.id for c in f.source}
    actual = ids.intersection(req["actual"])
    if k.startswith("video."):
        if f.input_status == "present" and not actual:
            raise ValueError("缺少实际输入依据")
        if not req["actual"] and f.input_status != "unknown":
            raise ValueError("无法核实原生输入")
    if f.status == "review":
        return
    visual = k.startswith("visual.")
    if k.startswith(("diagram.", "relation.")) and f.block != k.split(".", 1)[1]:
        raise ValueError("图号与证据不符")
    if k.startswith(("diagram.", "relation.")) and f.shot not in req["blocks"][f.block]["shots"]:
        raise ValueError("截图没有覆盖对应图示")
    if (visual or k.startswith(("diagram.", "relation."))) and not f.shot:
        raise ValueError("缺少截图")
    if not f.block and not visual and (f.status == "fail" or k.startswith(SOURCE)):
        if not (f.status == "fail" and k.startswith(("video.", "coverage."))):
            raise ValueError("缺少正文定位")
    if k.startswith("video."):
        refs = {i for i in ids if i.startswith("ref:")}
        if not refs or not refs.issubset(groups[k[6:]]):
            raise ValueError("缺少共同视频依据")
    elif k.startswith(SOURCE) and not actual:
        raise ValueError("缺少实际输入依据")


def validate_answer(answer, req, groups):
    rows, errors = [], []
    checks = req["checks"]
    by_key = {k: [] for k in checks}
    for f in Answer.model_validate(answer).findings:
        if f.check not in checks:
            errors.append("未知检查 " + f.check)
            continue
        by_key[f.check].append(f)
    for k, items in by_key.items():
        # A desktop pass and a mobile failure are independent observations.
        distinct_views = k.startswith("visual.") and len(items) == len(
            {f.shot.split("-")[0] for f in items if f.shot in req["shots"]}
        )
        if not items or (
            len(items) > 1 and not distinct_views and any(f.status == "pass" for f in items)
        ):
            errors.append(k + " 缺项或结论冲突")
            rows.append(pending(k, errors[-1]))
            continue
        seen = {}
        for f in items:
            try:
                validate(f, req, groups)
            except ValueError as exc:
                errors.append(k + " " + str(exc))
                rows.append(pending(k, errors[-1]))
                continue
            position = (f.block, compact(f.quote), f.shot, f.status)
            if not f.quote:
                position += (f.reason, tuple((s.id, s.quote) for s in f.source))
            if position not in seen:
                seen[position] = len(rows)
                rows.append(dict(**f.model_dump(), origin="judge"))
            elif f.status == "fail":
                index = seen[position]
                if WEIGHTS[f.severity] > WEIGHTS[rows[index]["severity"]]:
                    rows[index] = dict(**f.model_dump(), origin="judge")
    return rows, errors


def grade(req, folder, assets, profile, groups):
    if not profile:
        return [pending(k, "未启用 Judge") for k in req["checks"]], [], {}, None
    executable = shutil.which("pi")
    if not executable:
        raise RuntimeError("需要 Pi 运行环境")
    sdk = Path(executable).resolve().parents[2] / "dist/index.js"
    prompt = (ROOT / "rubric.md").read_text() + "\n" + json.dumps(req, ensure_ascii=False)
    schema = FullAnswer.model_json_schema()
    rating = schema["$defs"]["Rating"]["properties"]
    rating["key"]["enum"] = list(LABELS)
    rating["score"]["enum"] = list(range(-1, 7))
    fields = schema["$defs"]["Finding"]["properties"]
    fields["check"]["enum"] = list(req["checks"])
    fields["shot"]["enum"] = ["", *req["shots"]]
    # Large reports can exceed the provider's schema enum limit.
    if len(req["blocks"]) + len(req["shots"]) + len(req["checks"]) < 800:
        fields["block"]["enum"] = ["", *req["blocks"]]
    start = time.monotonic()
    path = folder / "receipt.json"
    receipt = {}
    try:
        invoke(sdk, folder, profile, prompt, schema, [assets / s for s in req["shots"]])
        answer = FullAnswer.model_validate(load(folder / "answer.json"))
        rows, errors = validate_answer({"findings": answer.findings}, req, groups)
        quality, invalid = assess(answer.ratings, req, rows, answer.passages, errors)
        errors.extend(invalid)
        if any(e.startswith("未知检查") for e in errors):
            quality = None
        if quality and "readability.flow" in req["checks"]:
            try:
                error = check_reading(req, folder, profile, sdk, quality, receipt)
            except (OSError, ValueError):
                # A failed reader artifact cannot erase the completed source audit.
                quality["axes"]["readability"].update(score=None, invalid=True)
                error = "独立初读文件读写失败"
            if error:
                quality["errors"].append(error)
                errors.append(error)
        receipt["status"] = "invalid" if errors else "validated"
        return rows, errors, receipt, quality
    finally:
        receipt.update({**(load(path) if path.exists() else {}), **receipt})
        if receipt.get("status") not in ("validated", "invalid"):
            receipt["status"] = "error"
        receipt["seconds"] = round(time.monotonic() - start, 2)
        save(path, receipt)


def invoke(sdk, folder, profile, prompt, schema, images):
    payload = dict(
        config=profile,
        artifacts=str(folder),
        prompt=prompt,
        schema=schema,
        images=[str(path) for path in images],
    )
    proc = subprocess.run(
        ["node", str(ROOT / "judge.mjs"), str(sdk)],
        text=True,
        capture_output=True,
        input=json.dumps(payload),
        timeout=900,
    )
    if proc.returncode:
        raise RuntimeError("Judge 未完成，见 receipt.json")


def check_reading(req, folder, profile, sdk, quality, receipt):
    sample = req["style_sample"]
    axis = quality["axes"]["readability"]
    axis["score"] = None
    if not sample or axis["invalid"]:
        return None
    dest = folder / "reader"
    dest.mkdir()
    body = {k: b["text"] for k, b in req["blocks"].items() if k.startswith("b")}
    material = dict(body=body, sample=sample)
    save(dest / "request.json", material)
    prompt = (ROOT / "reader.md").read_text() + "\n" + json.dumps(material, ensure_ascii=False)
    started = time.monotonic()
    meta = {}
    try:
        invoke(sdk, dest, profile, prompt, ReaderAnswer.model_json_schema(), [])
        readings = ReaderAnswer.model_validate(load(dest / "answer.json")).readings
        apply_readings(quality, sample, readings)
        meta["status"] = "validated"
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
        axis["invalid"] = True
        meta["status"] = "error"
        return f"初读复述未通过核验（{type(e).__name__}），见 reader 目录"
    finally:
        path = dest / "receipt.json"
        meta = {**(load(path) if path.exists() else {}), **meta}
        meta["seconds"] = round(time.monotonic() - started, 2)
        save(path, meta)
        receipt["reader"] = meta
