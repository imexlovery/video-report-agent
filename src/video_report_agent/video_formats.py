"""Pick a complete native-video download before fetching either track."""

import math
import re
from dataclasses import dataclass

TARGET_BYTES = 480_000_000
FILE_LIMIT = 512_000_000


def allow_480(title):
    """Only lower the text-resolution floor on clearly speech/action-led videos."""
    if re.search(
        r"课|教学|教程|图表|数据|代码|编程|投影|屏幕|论文|演示|架构|讲座|发布会|字幕|"
        r"ppt|excel|python|coding|tutorial|lecture|slides|presentation",
        title,
        re.I,
    ):
        return False
    return bool(
        re.search(
            r"访谈|对谈|对话|采访|播客|口播|聊天|闲聊|纪录片|实拍|做菜|厨师|美食|"
            r"旅游|旅行|健身|有氧|燃脂|HIIT|舞蹈|比赛|演唱会|vlog|podcast|interview|cooking",
            title,
            re.I,
        )
    )


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _size(fmt, duration):
    for key in ("filesize", "filesize_approx"):
        if _number(fmt.get(key)):
            return int(fmt[key])
    rate = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if _number(rate) and _number(duration):
        return math.ceil(rate * 125 * duration)
    return None


@dataclass(frozen=True)
class Choice:
    spec: str
    resolution: int
    estimate: int | None
    action: str


def choose_format(info):
    """Use yt-dlp's sorted formats, with its normal selection as the compatibility fallback."""
    simple = allow_480(info.get("title") or "")
    duration = info.get("duration")
    formats = [
        f
        for f in info.get("formats") or []
        if not f.get("has_drm") and re.fullmatch(r"[\w.-]+", f.get("format_id") or "")
    ]
    audio = [
        f
        for f in reversed(formats)
        if f.get("vcodec") == "none" and str(f.get("acodec")).startswith(("mp4a", "aac"))
    ]
    candidates = []
    for v in reversed(formats):
        codec = str(v.get("vcodec")).lower()
        if v.get("ext") != "mp4" or not codec.startswith(
            ("avc", "h264", "hev", "hvc", "h265", "av01", "av1")
        ):
            continue
        h = v.get("height")
        if not _number(h):
            continue
        res = min(h, v["width"]) if _number(v.get("width")) else h
        if not 480 <= res <= 1080:
            continue
        if not v.get("acodec"):
            continue
        separate = v["acodec"] == "none"
        for a in audio if separate else [None]:
            spec = v["format_id"]
            size = _size(v, duration)
            if a:
                spec += "+" + a["format_id"]
                sound = _size(a, duration)
                size = size + sound if size and sound else None
            candidates.append((res, spec, size, codec.startswith(("avc", "h264"))))
    if not candidates or (
        not simple
        and max(c[0] for c in candidates) < 720
        and any(_number(f.get("height")) and f["height"] >= 720 for f in formats)
    ):
        return None
    candidates.sort(key=lambda item: (item[0], item[3]), reverse=True)
    for res, spec, size, _ in candidates:
        if res >= (480 if simple else 720) and size and size * 1.015 <= TARGET_BYTES:
            return Choice(spec, res, size, "direct")
    # Keep detail on dense material. Verify unknown sizes after download.
    eligible = [c for c in candidates if simple or c[0] >= 720] or candidates
    res, spec, size, _ = min(eligible, key=lambda c: c[2] or 0)
    action = (
        "check"
        if not size or size <= TARGET_BYTES
        else ("transcode" if simple or res < 720 else "split")
    )
    return Choice(spec, res, size, action)
