"""Read only run artifacts. Keep local identifiers under 'trace', never report text."""

import json
import re
from collections import defaultdict
from html.parser import HTMLParser

TOKEN_KEYS = {
    "input": "input_tokens",
    "cached": "cached_input_tokens",
    "output": "output_tokens",
    "reasoning": "reasoning_output_tokens",
}
METRICS = ("input", "fresh", "cached", "output", "reasoning", "total", "seconds")
STATES = ("complete", "failed", "running", "invalid", "incomplete")


def obj(value):
    return value if isinstance(value, dict) else {}


def name(value):
    return value if isinstance(value, str) else ""


def number(value):
    return value if type(value) in (float, int) and 0 <= value < 1e15 else None


def count(value):
    return number(value) if type(value) is int else None


def read(path):
    # No following job-provided symlinks (including intermediate directories).
    if not path or not path.is_file() or path.is_symlink() or path.resolve() != path:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def record(path):
    try:
        return obj(json.loads(read(path) or "{}"))
    except (ValueError, RecursionError):
        return {}


def folders(root):
    if root.is_dir() and root.resolve() == root:
        return sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
    return []


def tokens(usage, warnings):
    parts = {k: count(obj(usage).get(v)) for k, v in TOKEN_KEYS.items()}
    for part, whole in (("cached", "input"), ("reasoning", "output")):
        if parts[part] is not None and parts[whole] is not None and parts[part] > parts[whole]:
            warnings.append("子项超过总量，子项留空")
            parts[part] = None
    if None in parts.values():
        warnings.append("用量缺项或无效")
    a, b, c = parts["input"], parts["cached"], parts["output"]
    return dict(
        **parts, fresh=None if None in (a, b) else a - b, total=None if None in (a, c) else a + c
    )


def strict_sum(values):
    return sum(values) if values and None not in values else None


def intervals(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    return merged


def media_info(calls, logged):
    """A page is a request, not another copy of its entire time range."""
    spans = defaultdict(list)
    pages = []
    for c in calls:
        start, end = number(c.get("start")), number(c.get("end"))
        modes = c.get("modalities")
        channels = [k for k in ("audio", "frames") if isinstance(modes, list) and k in modes]
        valid = None not in (start, end) and end > start
        ok = (
            c.get("ok", c.get("status") == "completed") is True
            and c.get("status", "completed") == "completed"
        )
        if ok and valid:
            for channel in ["any", *channels]:
                spans[channel].append((start, end))
        pages.append(
            dict(
                start=start,
                end=end,
                channels=channels,
                ok=ok,
                valid=valid,
                cursor=bool(c.get("cursor")) if logged else None,
                line=c.get("line") if logged else None,
                fps=number(c.get("fps")),
            )
        )
    ranges = {k: intervals(spans[k]) for k in ("any", "audio", "frames")}
    return dict(
        requests=len(pages),
        pages=pages,
        continuation=sum(p["cursor"] for p in pages) if logged else None,
        failed=sum(not p["ok"] for p in pages),
        invalid=sum(not p["valid"] for p in pages),
        distinct=len(set(spans["any"])),
        ranges=ranges,
        seconds={k: sum(b - a for a, b in v) for k, v in ranges.items()},
    )


def log_data(path, warnings):
    turns, calls, errors = [], [], 0
    damaged = False
    content = read(path)
    if content is None:
        warnings.append("尝试日志不可读")
    for line, raw in enumerate((content or "").splitlines(), 1):
        try:
            event = obj(json.loads(raw))
        except (ValueError, RecursionError):
            damaged = True
            warnings.append("日志有损坏或未写完的行")
            continue
        item = obj(event.get("item"))
        if event.get("type") == "turn.completed":
            turns.append((line, tokens(event.get("usage"), warnings)))
        elif event.get("type") == "item.completed":
            if item.get("type") == "error":
                errors += 1
            if name(item.get("tool")).split(".")[-1] == "video_view":
                calls.append(
                    dict(
                        obj(item.get("arguments")),
                        line=line,
                        ok=item.get("status") == "completed" and not item.get("error"),
                    )
                )
    usage = {field: strict_sum([u[k] for _, u in turns]) for k, field in TOKEN_KEYS.items()}
    return {} if damaged else usage, calls, [n for n, _ in turns], errors


class ReportShape(HTMLParser):
    """Read article text for matching only. Never render markup or export prose."""

    def __init__(self):
        super().__init__()
        self.headings = self.paragraphs = 0
        self.skip = []
        self.parts = []
        self.body_text = False
        self.content_tags = []

    def handle_starttag(self, tag, attrs):
        if tag in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
                   "meta", "param", "source", "track", "wbr"}:
            return
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        metadata = tag in ("p", "div", "header", "span") and "meta" in classes
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.append(tag)
        elif "hidden" in attributes or metadata or tag in {
            "head", "title", "style", "script", "template", "svg", "nav", "footer", "button",
            "details", "dialog", "iframe", "noscript",
        }:
            self.skip.append(tag)
        else:
            if tag in {"p", "li", "td", "dd", "div", "article", "main", "section", "blockquote",
                       "header", "h1", "h2", "h3", "h4", "h5", "h6"}:
                self.content_tags.append(tag)
            self.headings += tag in ("h1", "h2", "h3")
            self.paragraphs += tag in ("p", "li", "td")

    def handle_endtag(self, tag):
        if self.skip and tag == self.skip[-1]:
            self.skip.pop()
        elif not self.skip and self.content_tags and self.content_tags[-1] == tag:
            self.content_tags.pop()

    def handle_data(self, text):
        if not self.skip:
            if text.strip() and self.content_tags and not any(
                tag.startswith("h") for tag in self.content_tags
            ):
                self.body_text = True
            self.parts.append("".join(text.split()))


def parse_report(path):
    text = read(path)
    if not text or text.strip() == "UNAVAILABLE":
        return None
    parser = ReportShape()
    try:
        parser.feed(text)
        parser.close()
    except (ValueError, AssertionError, RecursionError):
        return None
    return parser


def shape(path):
    parser = parse_report(path)
    if parser and parser.body_text:
        return dict(
            characters=sum(map(len, parser.parts)),
            headings=parser.headings,
            blocks=parser.paragraphs,
        )


def visual(check):
    if not check:
        return None
    flags = check.get("flags")
    errors = check.get("errors")
    shots = count(check.get("shots"))
    failed = (
        check.get("rc") not in (0, 1)
        or errors not in ([], "[]")
        or not isinstance(flags, list)
        or not shots
    )
    return dict(
        status="异常" if failed else "有疑点" if flags else "已渲染",
        shots=shots,
        blocks=count(check.get("blocks")),
        flags=len(flags) if isinstance(flags, list) else None,
    )


def attempts(root, data, logs, warnings):
    declared = count(data.get("attempt"))
    last = max([declared or 1, *logs])
    consistent = (declared is None or declared == last) and not ("attempt" in data and not declared)
    if not consistent:
        warnings.append("尝试编号不一致")
    items = []
    for i in sorted(set(logs) | {last}):
        path = logs.get(i)
        usage, calls, lines, errors = log_data(path, warnings) if path else ({}, [], [], 0)
        media = media_info(calls, True) if lines or calls else None
        origin = "日志" if lines else "缺失"
        if i == last and declared in (None, last):
            result = obj(data.get("usage"))
            if result:
                origin = "回执"
                for k in TOKEN_KEYS.values():
                    if (
                        usage.get(k) is not None
                        and result.get(k) is not None
                        and (usage[k] != result[k])
                    ):
                        warnings.append("回执和日志用量不符，取回执并排除比较")
                        consistent = False
                usage = {**usage, **result}
            reads = data.get("reads")
            if isinstance(reads, list):
                if not calls and reads:
                    media = media_info([obj(c) for c in reads], False)
                    warnings.append("仅有媒体摘要，续页未知")
                elif not calls:
                    media = media_info([], True)
                elif len(calls) != len(reads):
                    warnings.append("媒体摘要与日志数量不符")
        if media and (media["invalid"] or media["failed"]):
            warnings.append("含失败请求或异常时段")
        items.append(
            dict(
                attempt=i,
                source=origin,
                lines=lines,
                errors=errors,
                trace=str(path.relative_to(root)) if path else None,
                tokens=tokens(usage, warnings),
                media=media,
            )
        )
    if last != len(items):
        warnings.append("缺少重试日志")
    sums = {
        k: strict_sum([a["tokens"][k] for a in items]) if last == len(items) else None
        for k in METRICS
        if k != "seconds"
    }
    return items, sums, consistent


def observe(root, folder, logs, checks):
    running = record(folder / "running.json")
    result = record(folder / "result.json")
    data = result or running
    warnings = []
    state = data.get("status")
    if state not in STATES:
        state = "incomplete" if not data or not state else "failed"
    if (folder / "result.json").exists() and not result:
        warnings.append("结果文件损坏或未写完")
        state = "invalid"
    if not result and state == "complete":
        state = "incomplete"
    if result and (count(running.get("attempt")) or 0) > (count(result.get("attempt")) or 1):
        data, state = running, "running"
        warnings.append("有较新的尝试")
    report = shape(folder / "report.html")
    if state == "complete" and (
        not report or not report["characters"] or data.get("returncode", 0) != 0
    ):
        warnings.append("缺少可读成稿或退出异常")
        state = "invalid"
    task = read(folder / "task.txt")
    inputs = obj(data.get("inputs"))
    kind = {
        (True, True): "转写＋视频",
        (False, True): "视频",
        (True, False): "转写",
        (False, False): "未知",
    }["transcript" in inputs, "video" in inputs]
    case, route = name(data.get("case")), name(data.get("route"))
    if not case or not route:
        warnings.append("缺少样本或方案")
        state = "invalid"
    items, sums, consistent = attempts(root, data, logs, warnings)
    seconds = number(data.get("elapsed"))
    if seconds is None:
        warnings.append("无有效耗时")
    source = str(folder.relative_to(root))
    trace = dict(
        folder=source,
        record="result.json" if data is result else "running.json",
        case=case,
        route=route,
        model=name(data.get("model")),
        provider=name(data.get("provider")),
        effort=name(data.get("effort")),
        inputs={
            k: name(inputs[k]) for k in ("video", "transcript", "skill", "writing") if k in inputs
        },
        video_id=name(data.get("video_id")),
        repeat=count(data.get("repeat")),
        check=folder.name if checks else None,
    )
    return dict(
        trace=trace,
        state=state,
        eligible=state == "complete" and consistent,
        kind=kind,
        report=report,
        task_chars=len(task) if task else None,
        visual=visual(checks),
        metrics=dict(**sums, seconds=seconds),
        attempts=items,
        retries=items[-1]["attempt"] - 1,
        warnings=list(dict.fromkeys(warnings)),
    )


def collect(root):
    rows = []
    for pool, sub in ((root, "jobs"), (root / "plus", "runs")):
        logs = defaultdict(dict)
        for file in sorted((pool / "logs").glob("*-*.jsonl")):
            match = re.fullmatch(r"(.+)-(\d{1,8})\.jsonl", file.name)
            if match:
                logs[match[1]][int(match[2]) + 1] = file
        checks = record(pool / "checks/index.json")
        for folder in folders(pool / sub):
            row = observe(root, folder, logs[folder.name], obj(checks.get(folder.name)))
            row["id"] = f"R{len(rows) + 1:03d}"
            rows.append(row)
    return rows
