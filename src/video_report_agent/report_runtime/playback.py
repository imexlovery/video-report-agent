"""Read-only playback for a single MP4. The writer chooses every read, including speed."""

import base64
import json
import math
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

# Keep decoder and stdio working sets bounded independently of the source's compression.
MAX_FRAMES = 48
MAX_BYTES = 15 * 1024 * 1024
MAX_SECONDS = 6000
# 64 MiB of decoded mono audio at 24 kHz/16-bit, leaving headroom for codec padding.
# This is a per-context transport allowance, not a cap on source duration or total reads.
PLAYBACK_SECONDS = 1320
# A single tool result can lose its last recordings before the context fills.
# 960 s preserved the final spoken markers in the subscription transport checks.
READ_SECONDS = 960
DEMUX = ["-protocol_whitelist", "file,pipe", "-f", "mov"]
Second = Annotated[float, Field(ge=0, le=MAX_SECONDS, allow_inf_nan=False)]
Span = Annotated[list[Second], Field(min_length=2, max_length=2)]


class InvalidMovie(ValueError):
    """The downloaded media cannot be processed as a whole movie."""


@dataclass(frozen=True)
class Movie:
    path: Path
    duration: float
    width: int
    height: int
    fps: float = 0
    rotated: bool = False

    @property
    def display_size(self):
        # FFmpeg autorotates the frame before applying the requested crop.
        return (self.height, self.width) if self.rotated else (self.width, self.height)

    @classmethod
    def open(cls, path):
        path = Path(path).resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != ".mp4":
            raise InvalidMovie("需要本地 MP4 文件")
        args = [
            "ffprobe",
            "-v",
            "error",
            *DEMUX,
            "-show_entries",
            "stream=codec_type,width,height,start_time,duration,avg_frame_rate:stream_side_data=rotation",
            "-of",
            "json",
            path,
        ]
        try:
            data = subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=20)
            tracks = json.loads(data)["streams"]
            video, sound = [
                next(t for t in tracks if t["codec_type"] == kind) for kind in ("video", "audio")
            ]
            lengths = [float(t["duration"]) for t in (sound, video)]
            starts = [float(t["start_time"]) for t in (sound, video)]
            w, h = video["width"], video["height"]
            if (
                not all(0.1 < n <= MAX_SECONDS for n in lengths)
                or not all(abs(t) <= 0.25 for t in starts)
                or abs(lengths[1] - lengths[0]) > 1
                or not (0 < w <= 8192 and 0 < h <= 8192)
            ):
                raise ValueError
        except (KeyError, StopIteration, ValueError, TypeError, subprocess.SubprocessError):
            raise InvalidMovie("需要起止对齐、含原声与画面的 MP4，最长 100 分钟") from None
        try:
            fps = float(Fraction(video.get("avg_frame_rate", "0")))
        except (ValueError, ZeroDivisionError, OverflowError):
            fps = 0
        rotated = any(
            item.get("rotation", 0) % 180 == 90 for item in video.get("side_data_list", [])
        )
        return cls(path, lengths[0], w, h, fps, rotated)


class Watch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    start: Second = 0
    end: Second | None = None
    audio: bool = True
    speed: float = Field(default=1, ge=1, le=3)
    every: float | None = Field(default=None, ge=0.1, le=MAX_SECONDS)
    excerpt: float | None = Field(default=None, ge=0.1, le=MAX_SECONDS)
    ranges: list[Span] = Field(default_factory=list, max_length=MAX_FRAMES)
    at: list[Second] = Field(default_factory=list, max_length=MAX_FRAMES)
    width: int = Field(default=1600, ge=240, le=1600)
    replay: bool = False

    def plan(self, duration):
        end = duration if self.end is None else min(duration, self.end)
        if not self.start < end or (self.audio and end - self.start < 0.1):
            raise ValueError("起止秒数必须在原片内，原声至少 0.1 秒")
        if self.every and (end - self.start) / self.every > MAX_FRAMES:
            raise ValueError(f"单次最多 {MAX_FRAMES} 帧，请增大 every 或缩短时间")
        times = set(self.at)
        if self.every:
            times.update(
                self.start + i * self.every
                for i in range(math.ceil((end - self.start) / self.every))
            )
        if len(times) > MAX_FRAMES or any(not self.start <= t < end for t in times):
            raise ValueError("画面时刻须落在所选区间内，且总数不超过 48")
        if not times and not self.audio:
            raise ValueError("请选择原声或指定画面秒数")
        if self.excerpt is not None and (not times or not self.audio):
            raise ValueError("分布听看需要 every 或 at，不能关闭原声")
        if self.ranges and (not self.audio or self.excerpt is not None):
            raise ValueError("ranges 选择多段原声，不能同时指定 excerpt 或关闭原声")
        spans = []
        if self.audio:
            if self.ranges:
                if any(not self.start <= a < b <= end for a, b in self.ranges):
                    raise ValueError("请提供在原片可用区间内的起止秒数对")
                spans = merged(self.ranges)
            elif self.excerpt is not None:
                spans = merged((t, min(t + self.excerpt, end)) for t in times)
            else:
                spans = [[self.start, end]]
            if any(b - a < 0.099 for a, b in spans):
                raise ValueError("末尾过短，请把最后的取样点提前")
        return end, sorted(times), spans


def merged(intervals):
    result = []
    for a, b in sorted(intervals):
        if result and a <= result[-1][1]:
            result[-1][1] = max(b, result[-1][1])
        else:
            result.append([a, b])
    return result


def frame(path, at, width, *, transform=None):
    """Use the PTS of the decoded frame, not the requested seek position."""
    filters = transform or f"scale={width}:{width}:force_original_aspect_ratio=decrease"
    p = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-xerror",
            *DEMUX,
            "-ss",
            str(at),
            "-copyts",
            "-threads",
            "2",
            "-i",
            path,
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-vf",
            f"{filters},showinfo=checksum=0",
            "-c:v",
            "mjpeg",
            "-q:v",
            "3",
            "-threads",
            "1",
            "-f",
            "image2pipe",
            "pipe:1",
        ],
        check=True,
        timeout=30,
        capture_output=True,
    )
    match = re.search(
        rb"\[Parsed_showinfo_\d+ [^\]]+\]\s+n:\s*0 .*?pts_time:([\d.eE+-]+)", p.stderr
    )
    if not match or not p.stdout.startswith(b"\xff\xd8"):
        raise ValueError("该时间点没有可解码画面，请选邻近的时刻")
    pts = float(match[1])
    if not math.isfinite(pts) or pts < 0 or abs(pts - at) > 1:
        raise ValueError("画面时间无法对齐")
    return pts, p.stdout


def sound(path, start, length, speed, *, m4a=None):
    encoder = (
        ["-c:a", "aac", "-b:a", "48k", "-f", "ipod", m4a]
        if m4a else ["-b:a", "32k", "-f", "mp3", "pipe:1"]
    )
    # Input -t is on the source clock. Changing tempo must not read past the requested end.
    p = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            *DEMUX,
            "-ss",
            str(start),
            "-t",
            str(length),
            "-i",
            path,
            "-map",
            "0:a:0",
            "-map_metadata",
            "-1",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "24000" if m4a else "16000",
            "-af",
            f"atempo={math.sqrt(speed)},atempo={math.sqrt(speed)}" if speed > 1 else "anull",
            "-progress",
            "pipe:2",
            *encoder,
        ],
        check=True,
        timeout=60,
        capture_output=True,
    )
    times = re.findall(rb"(?m)^out_time_us=(\d+)", p.stderr)
    data = m4a.read_bytes() if m4a else p.stdout
    if not times or not data or abs(int(times[-1]) / 1e6 - length / speed) > 0.2:
        raise ValueError("未能读全指定音轨，请缩小范围重试")
    return data


def blob(kind, mime, data):
    return dict(type=kind, mimeType=mime, data=base64.b64encode(data).decode("ascii"))


def label(text):
    return dict(type="text", text=text)


class Player:
    """One pipe, one capability. No caller-supplied paths or external network requests."""

    def __init__(self, movie, *, byte_limit=64 * 1024 * 1024):
        self.movie = movie
        self.byte_limit = byte_limit
        self.seen = set()
        self.sent = 0
        self.heard = []
        self.remaining = PLAYBACK_SECONDS

    def watch(self, args, *, client=False, transform=None, check=None):
        opt = Watch.model_validate(args)
        end, times, spans = opt.plan(self.movie.duration)
        key = (
            tuple(map(tuple, spans)),
            opt.speed if opt.audio else 0,
            tuple(times),
            (transform or opt.width) if times else 0,
        )
        if key in self.seen:
            raise ValueError("这一读法已经返回。沿用已有内容，或精看未解决的细节")
        if (
            spans
            and not opt.replay
            and any(a <= start < stop <= b for a, b in self.heard for start, stop in spans)
        ):
            raise ValueError(
                "有整段原声已返回。请只取新段，补看画面设 audio=false，"
                "确需局部重听可设 replay=true。"
            )
        path = self.movie.path
        content, samples, audio = [], [], []
        consumed = sum(b - a for a, b in spans) / opt.speed
        if consumed > READ_SECONDS:
            raise ValueError(
                f"单次原声最多播放 {READ_SECONDS} 秒，此次未取材。"
                f"本轮还有 {int(self.remaining)} 秒，可在本轮分开请求。"
            )
        if consumed > self.remaining:
            raise ValueError(
                f"本轮只剩 {int(self.remaining)} 秒播放容量。请选择能装下的区间，"
                "或保存时间笔记后在新一轮继续。未返回这次的声画。"
            )
        for a, stop in spans:
            if client:
                # One unbroken M4A clip per native video_read result.
                with TemporaryDirectory() as tmp:
                    data = sound(path, a, stop - a, 1, m4a=Path(tmp) / "audio.m4a")
                content.append(blob("audio", "audio/mp4", data))
                audio.append([a, stop])
                continue
            # Split only for timestamp orientation and per-recording limits.
            while a < stop:
                b = min(stop, a + 240)
                if stop - b < 0.5:
                    b = stop
                data = sound(path, a, b - a, opt.speed)
                content += [
                    label(f"原片 {a:g}–{b:g} 秒，{opt.speed:g} 倍播放。定位用原片秒数。"),
                    blob("audio", "audio/mpeg", data),
                ]
                audio.append([a, b])
                a = b

        def decode(at):
            if check:
                check()
            if transform:
                return frame(path, at, opt.width, transform=transform)
            return frame(path, at, opt.width)

        with ThreadPoolExecutor(max_workers=3) as pool:
            for t, data in pool.map(decode, times):
                if client and (t < opt.start - 1e-6 or (samples and t <= samples[-1])):
                    raise ValueError("画面时间重复或超出请求区间")
                if t >= self.movie.duration or t >= end:
                    raise ValueError("片尾已没有画面，请向前选取")
                content.extend([label(f"画面 {t:.3f} 秒"), blob("image", "image/jpeg", data)])
                samples.append(t)
        size = sum(len(c.get("data", "")) for c in content)
        if size > MAX_BYTES or self.sent + size > self.byte_limit:
            raise ValueError("材料过大，请缩小本次音画范围")
        self.seen.add(key)
        self.sent += size
        self.heard = merged(self.heard + audio)
        self.remaining -= consumed
        meta = dict(audio=audio, frames=samples, speed=opt.speed, width=opt.width)
        if self.heard:
            content.append(
                label(
                    f"已给过原声的区间（原片秒）{self.heard}，"
                    f"本轮剩余播放容量 {int(self.remaining)} 秒。仅有具体疑点才回听，"
                    "已有材料够用就成稿。"
                )
            )
        return dict(content=[label(json.dumps(meta, separators=(",", ":"))), *content])


def tool(movie):
    return dict(
        name="watch",
        description=(
            f"唯一 MP4 原片，{movie.duration:.3f} 秒，{movie.width}×{movie.height}，有原声。"
            "任意选取 [start,end) 绝对秒数，不填就是整片。audio 默认 true 听原声，"
            "speed 自选 1–3 倍，定位仍用原片时间。看画面请指定 every（每隔多少秒一张）"
            "或 at（指定秒数数组），width 默认为 1600 像素，可按需调低，每次最多 48 帧。"
            "仅看画面请传 audio=false。可在一次调用中同时听原声和看画面。"
            "另给 excerpt 可从每个选取时刻起听指定秒数。需要不同长度的多段原声时"
            "一次传 ranges=[[起,止],[起,止]]。两者都省略则听连续原声。"
            "有具体听辨疑点才设 replay=true 回听已读区间。"
            f"每次播放至多 {READ_SECONDS} 秒，本轮可多次请求，累计最多 {PLAYBACK_SECONDS} 秒，"
            "按所选原声秒数除以倍速计算。"
        ),
        inputSchema=Watch.model_json_schema(),
        annotations=dict(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    )


def serve(movie, incoming, outgoing, log=None):
    player = Player(movie)
    for line in incoming:
        started = time.monotonic()
        req = json.loads(line)
        if "id" not in req:
            continue
        method, params = req.get("method"), req.get("params", {})
        message = dict(jsonrpc="2.0", id=req["id"])
        receipt = None
        if method == "initialize":
            message["result"] = dict(
                protocolVersion=params["protocolVersion"],
                capabilities={"tools": {}},
                serverInfo=dict(name="vreport", version="1"),
            )
        elif method == "tools/list":
            message["result"] = {"tools": [tool(movie)]}
        elif method == "tools/call" and params.get("name") == "watch":
            try:
                message["result"] = player.watch(params.get("arguments", {}))
                if log:
                    parts = message["result"]["content"]
                    meta = json.loads(parts[0]["text"])
                    meta["read_id"] = len(player.seen)
                    parts[0] = label(json.dumps(meta, separators=(",", ":")))
                    receipt = dict(
                        meta=meta,
                        kinds=[c["type"] for c in parts if c.get("data")],
                        arguments=params.get("arguments", {}),
                    )
            except (OSError, subprocess.SubprocessError, ValidationError):
                message["result"] = dict(
                    isError=True, content=[label("参数或解码失败，未返回音画")]
                )
            except ValueError as exc:
                message["result"] = dict(isError=True, content=[label(str(exc)[:150])])
        elif method == "ping":
            message["result"] = {}
        else:
            message["error"] = dict(code=-32601, message="Method not found")
        print(json.dumps(message, ensure_ascii=False), file=outgoing, flush=True)
        if receipt:
            # codex exec may abbreviate large binary payloads in its JSON event stream.
            # Confirm what actually left this pipe, paired with the CLI completion event.
            receipt["seconds"] = time.monotonic() - started
            print(json.dumps(receipt), file=log, flush=True)


if __name__ == "__main__":
    with Path(sys.argv[2]).open("x") as log:
        serve(Movie.open(sys.argv[1]), sys.stdin, sys.stdout, log)
