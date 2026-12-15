"""Original-file capability and evidence index shared by local and hosted playback."""

import base64
import math
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass, field

from ..next_report.evidence import Evidence
from .playback import PLAYBACK_SECONDS, Movie, Watch, frame, merged


def _time(t, duration):
    if type(t) not in (int, float) or not 0 <= t <= duration:
        raise ValueError("原片时间无效")
    return t


def local_read(args, meta, content, movie, receipts=None):
    """Check real multimodal parts, their sequence and their match to the model's request."""
    request = Watch.model_validate(args)
    end, expected, spans = request.plan(movie.duration)
    audio, frames = meta["audio"], meta["frames"]
    if not isinstance(audio, list) or not isinstance(frames, list):
        raise ValueError("无效读片回执")
    parts = [c for c in content if c["type"] != "text"]
    kinds = ["audio"] * len(audio) + ["image"] * len(frames)
    if receipts is not None:
        sent = receipts.pop(meta["read_id"])
        if sent["arguments"] != args or sent["meta"] != meta or sent["kinds"] != kinds:
            raise ValueError("播放器记录和返回内容不一致")
    elif [c["type"] for c in parts] != kinds or not all(c.get("data") for c in parts):
        raise ValueError("音画内容不完整")
    if (
        request.audio != bool(audio)
        or len(expected) != len(frames)
        or meta["speed"] != request.speed
        or meta["width"] != request.width
    ):
        raise ValueError("音画内容与请求不符")
    cursor = request.start
    for a, b in audio:
        if _time(a, movie.duration) < cursor or not a < _time(b, movie.duration) <= end:
            raise ValueError("原声音轨区间无效")
        cursor = b
    if merged(audio) != spans:
        raise ValueError("音轨未覆盖所选区间")
    for target, t in zip(expected, frames, strict=True):
        if abs(_time(t, movie.duration) - target) > 1 or t >= end:
            raise ValueError("画面与选取位置不符")
    return dict(
        start=request.start,
        end=end,
        speed=request.speed,
        width=request.width,
        excerpt=request.excerpt,
        frames=frames,
        audio=audio,
        status="ok",
        **({"decoder_seconds": sent["seconds"]} if receipts is not None else {}),
    )


def hosted_reads(output, file_id, movie):
    """Server outputs expose frame PTS and audio *start*, not decoded audio duration."""
    calls, results = {}, {}
    for item in output:
        kind = item["type"]
        if kind not in ("video_read_call", "video_read_call_output"):
            continue
        index = calls if kind == "video_read_call" else results
        key = item["call_id"]
        if (
            not isinstance(key, str)
            or not key
            or key in index
            or item.get("execution", "server") != "server"
            or item.get("file_id", file_id) != file_id
        ):
            raise ValueError("视频调用与本次上传不符")
        index[key] = item
    if results.keys() - calls.keys():
        raise ValueError("视频输出没有对应的请求")
    reads = []
    for key, call in calls.items():
        response = results.get(key, {})
        media = response.get("output")
        if (
            call.get("status") != "completed"
            or response.get("status") != "completed"
            or not isinstance(media, dict)
        ):
            reads.append(dict(status="unverified"))
            continue
        a = _time(call.get("start_seconds", 0), movie.duration)
        b = _time(min(call.get("end_seconds", movie.duration), movie.duration), movie.duration)
        frames = [_time(f["timestamp_seconds"], movie.duration) for f in media.get("frames", [])]
        if not a < b or any(not a <= t < b for t in frames):
            raise ValueError("返回画面超出请求")
        row = dict(start=a, end=b, frames=frames, audio=[], status="ok")
        if media.get("audio") is not None:
            start = _time(media["audio"]["start_seconds"], movie.duration)
            if not a <= start < b:
                raise ValueError("返回音轨超出请求")
            row["audio_start"] = start
        elif not frames:
            row["status"] = "unverified"
        reads.append(row)
    return reads


@dataclass
class Original:
    movie: Movie
    hosted: bool
    attribution: str = ""
    stills: bool = False
    illustrated: list = field(default_factory=list)
    reads: list = field(default_factory=list)
    upload: dict = field(default_factory=dict)
    cleanup: ExitStack = field(default_factory=ExitStack)
    file_id: str | None = field(default=None, repr=False)

    def summary(self):
        audio = [pair for r in self.reads for pair in r.get("audio", [])]
        covered = merged(audio)
        seconds = sum(b - a for a, b in covered)
        frames = [t for r in self.reads for t in r.get("frames", [])]
        return dict(
            reader="video_read" if self.hosted else "watch",
            duration=self.movie.duration,
            reads=self.reads,
            audio_intervals=None if self.hosted else covered,
            audio_seconds=None if self.hosted else seconds,
            replay_seconds=None if self.hosted else sum(b - a for a, b in audio) - seconds,
            frame_count=len(frames),
            distinct_frames=len(set(frames)),
            stills_enabled=self.stills,
            stills=self.illustrated,
            **({"upload": self.upload} if self.hosted else {}),
        )

    def require_both(self):
        if not any(r.get("frames") for r in self.reads) or not any(
            r.get("audio") or "audio_start" in r for r in self.reads
        ):
            raise ValueError("原片没有同时返回可核对的原声和画面")

    def evidence(self, *, allow_partial=False):
        """One-second source addresses. Only returned media can supply an address."""
        spans = []
        frames = set()
        for read in self.reads:
            if read["status"] != "ok":
                continue
            spans.extend(read["audio"])
            if "audio_start" in read:
                # This is a requested range with an audio result, never a duration measurement.
                spans.append([read["audio_start"], read["end"]])
            frames.update(int(t) for t in read["frames"])
        if not allow_partial or not (spans or frames):
            self.require_both()
        sound = {i for a, b in merged(spans) for i in range(int(a), math.ceil(b))}
        lines = []
        for i in sorted(sound | frames):
            label = "原声请求有返回" if self.hosted else "已提供原声"
            detail = "、".join(
                t for flag, t in ((i in sound, label), (i in frames, "画面")) if flag
            )
            end = math.ceil(min(i + 1, self.movie.duration) * 1000) / 1000
            lines.append(f"[unit-{i:06d} | {i}–{end:.3f}s] {detail}")
        source = Evidence("\n".join(lines))
        source.origin_note = (
            "音频覆盖时长未知，章节定位仅按有返回的请求与画面时间整理。"
            if self.hosted
            else f"原片共 {self.movie.duration:.0f} 秒，"
            f"取材包含约 {self.summary()['audio_seconds']:.0f} 秒不重复原声。"
        )
        if self.attribution:
            source.header.append(self.attribution)
        return source

    def illustrate(self, article):
        """Resolve an opt-in still from an already returned frame, never from prompt URLs."""
        available = {}
        for read in self.reads:
            for t in read.get("frames", []):
                available.setdefault(f"unit-{int(t):06d}", t)
        size = 0
        for item in article.body.findall("p[@class='still']"):
            uid = item.get("data-source-units", "")
            if uid not in available or uid in article.stills:
                self.illustrated.append(dict(status="caption_only"))
                continue
            pts = available[uid]
            try:
                # Re-decode at presentation size. A seek rounding to a different frame
                # must never silently substitute a different observation.
                actual, data = frame(
                    self.movie.path, max(0, pts - 0.0005), min(self.movie.width, 1280)
                )
                if abs(actual - pts) > 0.002 or size + len(data) > 6 * 1024 * 1024:
                    raise ValueError("未取得可交付的已读画面")
            except (OSError, ValueError, subprocess.SubprocessError):
                self.illustrated.append(dict(status="caption_only", pts=pts))
                continue
            article.stills[uid] = (pts, base64.b64encode(data).decode("ascii"))
            self.illustrated.append(dict(status="embedded", pts=pts))
            size += len(data)

    def instructions(self, reading, can_continue=True):
        tool = "video_read" if self.hosted else "movie.watch"
        text = (
            f"材料为一整份 {self.movie.duration:.3f} 秒的 MP4，无转写。"
            '正文 data-source-units 只填直接证据所在的原片整数秒数，如 "28 132"。'
            "连续叙述标最有用的定位点，跨处才分列。不填播放进度、倍速后的时间或区间。"
        )
        if reading:
            text += (
                f"用 {tool} 自主读取原声和画面。由你选时间、密度和清晰度。"
                "先把握全片，包括后段的转折。对话听清是谁接谁的话。"
                "数字、专名、屏幕演示和否定词会改变结论时，看清对应镜头或回听原句，"
                "不要用邻近画面猜细节。静帧只能证明该时刻。"
                "证据足够就写，合并同类取证，已返回的材料无需重复获取。"
            )
            if not self.hosted:
                text += (
                    "watch 范围能装下时可省略 start/end 一次听完整片，用 every 选画面间隔，"
                    "或用 at 选取画面秒数。只补看画面时 audio=false。"
                    "原声可自选倍速。术语密集、多人插话时重在听准，快听存疑处可还原速。"
                )
                if self.movie.duration > PLAYBACK_SECONDS:
                    text += (
                        f"本轮音频容量为播放 {PLAYBACK_SECONDS} 秒，消耗为原片秒数除以倍速。"
                        "按话题或时间分批，自定区间，先判断哪些部分需要完整听。"
                    )
                    if can_continue:
                        text += "需要接着读就用 bookmark 带上简短笔记，别从头重放。"
                    if self.movie.duration > 3 * PLAYBACK_SECONDS:
                        text += (
                            "长片还可以分布听看。用 every 或 at 横跨首尾选点，加 excerpt 指定"
                            "每个时刻向后听几秒。自选密度，留出精听转折和片尾的余量。"
                            "区间之间的内容未知，引用须落在实际返回的区间。"
                            "需要连续听清则照常分批，不把局部观察推断成全片。"
                        )
        if self.reads:
            audio = [pair for r in self.reads for pair in r.get("audio", [])]
            audio += [[r["audio_start"], r["end"]] for r in self.reads if "audio_start" in r]
            frames = sorted({int(t) for r in self.reads for t in r.get("frames", [])})
            text += f"此前有原声返回的请求区间 {merged(audio)}，取过画面的秒数 {frames}。"
        if self.stills:
            text += (
                "读者若需要亲眼辨认图上位置、读数或操作变化，可选少量最有解释力的原片画面。"
                '用单独一行顶层 <p class="still" data-source-units="实际帧所在整数秒">'
                "一句独立可读的具体说明</p>，程序配图。每处只填一个已看到画面的原片秒数，"
                "截去小数，不能用只有声音的位置。放在解释该处问题的正文旁。"
                "自行决定是否需要精看。先看清图表标题、单位和基准，口述与图上口径分开。"
                "不配纯口播头像、装饰或与文章重复的截图。"
            )
        return text
