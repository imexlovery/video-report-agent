"""Original-file capability and evidence index shared by local and hosted playback."""

import base64
import math
import subprocess
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from ..failures import MissingOriginalEvidence
from ..next_report.evidence import Evidence
from .playback import PLAYBACK_SECONDS, READ_SECONDS, Movie, Watch, frame, merged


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


def request_summary(call):
    # Never persist provider IDs, URLs, binary content or diagnostic strings.
    summary = {}
    modalities = call.get("modalities")
    if isinstance(modalities, list):
        summary["requested"] = [m for m in ("audio", "frames") if m in modalities]
    options = call.get("frames")
    if isinstance(options, dict):
        size = options.get("size")
        for key in ("fps", "width", "height"):
            source = options if key == "fps" else size
            value = source.get(key) if isinstance(source, dict) else None
            if type(value) in (int, float) and 0 < value <= 100000:
                summary[key] = value
    return summary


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
            or item.get("execution") != "server"
            or (kind == "video_read_call" and item.get("file_id") != file_id)
            or ("file_id" in item and item["file_id"] != file_id)
        ):
            raise ValueError("视频调用与本次上传不符")
        index[key] = item
    if results.keys() - calls.keys():
        raise ValueError("视频输出没有对应的请求")
    reads = []
    for key, call in calls.items():
        response = results.get(key, {})
        media = response.get("output")
        summary = request_summary(call)
        if (
            call.get("status") != "completed"
            or response.get("status") != "completed"
            or not isinstance(media, dict)
        ):
            for name in ("start_seconds", "end_seconds"):
                value = call.get(name)
                if type(value) in (int, float) and 0 <= value <= movie.duration:
                    summary[name] = value
            reads.append(dict(status="unverified", **summary))
            continue
        a = _time(call.get("start_seconds", 0), movie.duration)
        b = _time(min(call.get("end_seconds", movie.duration), movie.duration), movie.duration)
        items = media.get("frames")
        if items is not None and not isinstance(items, list):
            raise ValueError("画面回执不是列表")
        frames = [_time(f["timestamp_seconds"], movie.duration) for f in items or []]
        if not a < b or any(not a <= t < b for t in frames):
            raise ValueError("返回画面超出请求")
        row = dict(start=a, end=b, frames=frames, audio=[], status="ok", **summary)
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
    remote: ExitStack = field(default_factory=ExitStack, init=False, repr=False)
    file_id: str | None = field(default=None, repr=False)

    checkpoint: Callable | None = field(default=None, repr=False, kw_only=True)
    client: bool = field(default=False, kw_only=True)
    offset: float = 0
    parts: list["Original"] = field(default_factory=list)

    def release_uploads(self):
        # Keep local transcodes available for stills until rendering completes.
        for part in self.parts or [self]:
            part.remote.close()

    def prepare(self, output, slots, title):
        from ..video_formats import TARGET_BYTES
        from .upload_media import part_count, prepare_upload

        if self.client or not self.hosted or (
            self.movie.path.stat().st_size <= TARGET_BYTES
            and part_count(self.movie.duration, slots) == 1
        ):
            return
        folder = self.cleanup.enter_context(TemporaryDirectory(dir=output, prefix=".astra-"))
        sources = prepare_upload(self.movie, Path(folder), slots, title)
        self.upload.update(mode="split" if len(sources) > 1 else "transcode", parts=[])
        for offset, movie in sources:
            part = Original(movie, True, offset=offset)
            self.parts.append(part)
            self.cleanup.enter_context(part.cleanup)
            self.upload["parts"].append(dict(
                offset=offset, duration=movie.duration, bytes=movie.path.stat().st_size,
                width=movie.width, height=movie.height, upload=part.upload,
            ))

    def record_reads(self, part, reads):
        if part is self:
            self.reads.extend(reads)
            return
        # hosted_reads already validated the file ID and all local timestamps.
        part.reads.extend(reads)
        for read in reads:
            if read["status"] != "ok":
                self.reads.append(read)
                continue
            shifted = dict(read)
            for key in ("start", "end", "audio_start"):
                if key in read:
                    shifted[key] = min(self.movie.duration, part.offset + read[key])
            shifted["frames"] = [
                t + part.offset for t in read["frames"] if t + part.offset < self.movie.duration
            ]
            self.reads.append(shifted)

    def summary(self):
        audio = [pair for r in self.reads for pair in r.get("audio", [])]
        covered = merged(audio)
        unknown = self.hosted and not self.client
        seconds = sum(b - a for a, b in covered)
        frames = [t for r in self.reads for t in r.get("frames", [])]
        return dict(
            reader="video_read" if self.hosted else "watch",
            duration=self.movie.duration,
            reads=self.reads,
            audio_intervals=None if unknown else covered,
            audio_seconds=None if unknown else seconds,
            replay_seconds=None if unknown else sum(b - a for a, b in audio) - seconds,
            frame_count=len(frames),
            distinct_frames=len(set(frames)),
            stills_enabled=self.stills,
            stills=self.illustrated,
            **({"upload": self.upload} if self.hosted and not self.client else {}),
            **({"execution": "client"} if self.client else {}),
        )

    def frame_points(self):
        # A burst from a single shot cannot establish sampling across a long video.
        points = []
        for second in sorted(self.frame_seconds()):
            if not points or second - points[-1] >= 30:
                points.append(second)
        return len(points)

    def missing_channel(self):
        for part in self.parts:
            if missing := part.missing_channel():
                return missing
        frames = self.frame_points() >= (3 if self.movie.duration >= 300 else 1)
        sound = any(
            r.get("audio") or "audio_start" in r for r in self.reads if r["status"] == "ok"
        )
        if not frames:
            return "画面" if sound else "原声和画面"
        return None if sound else "原声"

    def require_both(self):
        if missing := self.missing_channel():
            raise MissingOriginalEvidence(missing)

    def frame_seconds(self):
        return {int(t) for r in self.reads if r["status"] == "ok" for t in r.get("frames", [])}

    def sampling_instruction(self):
        duration = self.movie.duration
        text = ""
        if self.hosted and not self.client and duration > 600:
            text = (
                "按内容选取有代表性的原声，兼顾开头、转折和结尾。"
                "本轮所有音频请求合计控制在 600 秒以内，不重复获取已经确认的材料。"
            )
        if self.reads:
            return text
        if duration >= 300:
            # Leave headroom for rounding. An extra sample after the final PTS
            # would make the local decoder reject the entire overview.
            target = 9.5 if self.client else 10
            cadence = (
                f"全段可用 fps={target / duration:.6f}"
                if self.hosted else f"全段可用 every={duration / 10:.2f}"
            )
            text += (
                f"先稀疏概览整段，建议均匀取 8–12 帧（{cadence}），"
                "至少核实三个间隔不小于 30 秒的画面，兼顾前中后段。"
            )
        if self.hosted:
            if duration >= 300:
                text += "概览帧宽度建议 320 像素，高清仅用于局部核对。"
            text += (
                '先单独用 modalities=["frames"] 取代表性画面，再分段用 '
                'modalities=["audio"] 听原声。不能把请求当作已返回。'
            )
        return text + "小字和图表在对应秒数单独取高清帧，快速动作只在短窗口提高帧率。"

    def recovery_instruction(self, missing):
        tool = "video_read" if self.hosted else "movie.watch"
        hint = ""
        if self.hosted:
            if "画面" in missing:
                hint += '单独请求 modalities=["frames"]，按关键时刻分开取短片段，指定 fps。'
            if "原声" in missing:
                hint += '单独请求 modalities=["audio"]，先核实关键语句。'
        elif missing == "画面":
            hint = "设 audio=false，用 at 指定关键秒数。"
        if "画面" in missing and self.movie.duration >= 300:
            hint += "长片至少核实三个间隔不小于 30 秒的画面，分别选取前中后段。"
        return (
            f"原片已开放，缺少{missing}。先用 {tool} 补读{missing}，核对工具实际返回结果。"
            + hint + "只改文字不能补齐证据。"
        )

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
            label = "原声请求有返回" if self.hosted and not self.client else "已提供原声"
            detail = "、".join(
                t for flag, t in ((i in sound, label), (i in frames, "画面")) if flag
            )
            end = math.ceil(min(i + 1, self.movie.duration) * 1000) / 1000
            lines.append(f"[unit-{i:06d} | {i}–{end:.3f}s] {detail}")
        source = Evidence("\n".join(lines))
        source.original_duration = self.movie.duration
        source.origin_note = (
            "音频覆盖时长未知，章节定位仅按有返回的请求与画面时间整理。"
            if self.hosted and not self.client
            else f"原片共 {self.movie.duration:.0f} 秒，"
            f"取材包含约 {self.summary()['audio_seconds']:.0f} 秒不重复原声。"
        )
        if self.attribution:
            source.header.append(self.attribution)
        return source

    def illustrate(self, article):
        """Resolve an opt-in still from an already returned frame, never from prompt URLs."""
        available = {}
        full_frames = set()
        for part in self.parts or [self]:
            for read in part.reads:
                if read["status"] != "ok":
                    continue
                for t in read.get("frames", []):
                    absolute = part.offset + t
                    if absolute < self.movie.duration:
                        key = f"unit-{int(absolute):06d}"
                        # Crops count for ambiguity but never authorize a full frame.
                        available.setdefault(key, set()).add((part.movie, t, absolute))
                        if not read.get("cropped"):
                            full_frames.add(key)
        size = 0
        from .attempts import time_left

        for item in article.body.findall("p[@class='still']"):
            if time_left() < 45:
                self.illustrated.append(dict(status="caption_only", reason="deadline"))
                continue
            uid = item.get("data-source-units", "")
            if uid not in full_frames or len(available[uid]) != 1 or uid in article.stills:
                self.illustrated.append(dict(status="caption_only"))
                continue
            ((movie, local, pts),) = available[uid]
            try:
                # Re-decode at presentation size. A seek rounding to a different frame
                # must never silently substitute a different observation.
                actual, data = frame(
                    movie.path, max(0, local - 0.0005), min(movie.width, 960)
                )
                if abs(actual - local) > 0.002 or size + len(data) > 6 * 1024 * 1024:
                    raise ValueError("未取得可交付的已读画面")
            except (OSError, ValueError, subprocess.SubprocessError):
                self.illustrated.append(dict(status="caption_only", pts=pts))
                continue
            article.stills[uid] = (pts, base64.b64encode(data).decode("ascii"))
            self.illustrated.append(dict(status="embedded", pts=pts))
            size += len(data)

    def instructions(self, reading, can_continue=True, *, brief=False):
        tool = "video_read" if self.hosted else "movie.watch"
        text = (
            f"原片总长 {self.movie.duration:.3f} 秒，无转写。"
            '正文 data-source-units 只填直接证据所在的原片整数秒数，如 "28 132"。'
            "同一论据只标最有用的时刻，跨处才分列。不要重复枚举相邻秒数。"
        )
        if len(self.parts) > 1:
            last = self.parts[-1]
            text += (
                f"全片按时间顺序分段。当前只开放最后一段，长 {last.movie.duration:.3f} 秒。"
                f"video_read 使用段内秒数，引用时先加 {last.offset:.6f} 秒再取整。"
                "此前笔记使用全片秒数。合并接缝处重复内容，结合全部笔记交一份连贯报告。"
            )
        if reading:
            active = self.parts[-1] if self.parts else self
            text += active.sampling_instruction()
            text += (
                f"用 {tool} 自主读取原声和画面。提交前必须确认既有原声返回，也有实际画面帧。"
                "若只返回一种，立即补读缺少的那一种。由你选时间、密度和清晰度。"
                "先把握全片，包括后段的转折。对话听清是谁接谁的话。"
                "数字、专名、屏幕演示和否定词会改变结论时，看清对应镜头或回听原句，"
                "屏幕读数和口述各按自己的基准。模糊处只写能确定的精度，静帧只证明该时刻。"
                "合并同类取证。已有直接证据就动笔，别重复获取已确认的材料。"
            )
            if self.client:
                text += (
                    "可随时回看整片任意区间。每批原声合计最多 240 秒，单次最多 48 帧，"
                    "本轮合计最多 1080 秒原声、64 帧。请求过大时缩短范围。"
                    "按内容选择重点区间，可在音画结果返回后继续取材。已有笔记的部分按需复核。"
                )
                if can_continue:
                    text += "仍需续读时用 bookmark 保留带秒数的关键事实、人物、条件与待核问题。"
            if not self.hosted:
                text += (
                    "watch 范围能装下时可省略 start/end 一次听完整片，用 every 选画面间隔，"
                    "或用 at 选取画面秒数。只补看画面时 audio=false。"
                    "多处原声可在一次 watch 里用 ranges 批量列出各自的起止秒数，"
                    "如 [[25,70],[250,280]]，避免逐处往返。"
                )
                if self.movie.duration <= READ_SECONDS:
                    text += (
                        "本片原速一次就能听完，优先原速保留语气。实操解说要对照前后说法，"
                        "把动作、条件和程度听清再写，避免把亲眼所见与凭经验猜出的做法混写。"
                        "倍速和回看位置由你选。"
                    )
                else:
                    text += (
                        "原声可自选倍速。术语密集、多人插话时重在听准，快听存疑处可还原速。"
                        f"单次音频可播放 {READ_SECONDS} 秒，本轮多次累计 {PLAYBACK_SECONDS} 秒，"
                        "消耗为原片秒数除以倍速。可在本轮分批，按内容选择最合适的范围。"
                    )
                    if can_continue:
                        text += (
                            "需要接着读可用 bookmark。只用「秒 人物 事实短语」串起改变判断的细节、"
                            "关键例证与待回答的问题。不逐段做摘要，不用写完整句。"
                        )
                    if self.movie.duration > 3 * PLAYBACK_SECONDS:
                        text += (
                            "优先听完。先估算整片在能听清的倍速下怎么合并相邻区间，"
                            "长段连听，难辨处单独核实。画面没有变化就不反复采集。"
                            "也可用 every 或 at 配合 excerpt 分布试听，不推断未读的经过。"
                        )
        chronological = self.hosted and not brief
        if not chronological:
            text += "标题直接写发现或动作，确有疑问才问，别连续设问。"
        text += (
            "用日常话讲清谁做了什么、结果怎样。换人、换对象或换轮次就点明，少用含混的代词。"
            "让否定和条件紧挨动作，写清前后状态与判断信号。"
            "难处先用原例讲清中间一步，再给术语。宁删重复，不省因果。"
            "交稿前顺读一遍，删去预告、套话和重复表态。"
        )
        if self.movie.duration > 3600 and not brief and not chronological:
            text += (
                "无需逐项对照的长片写成连贯特稿。保留各条主线，把后来出现的反驳和条件接回原判断。"
                "对谈写清各自处境和回应，少写转述套语。同一情节选最能说明问题的时刻定位。"
            )
        if self.reads:
            audio = [pair for r in self.reads for pair in r.get("audio", [])]
            audio += [[r["audio_start"], r["end"]] for r in self.reads if "audio_start" in r]
            frames = sorted(self.frame_seconds())
            text += f"此前有原声返回的请求区间 {merged(audio)}，取过画面的秒数 {frames}。"
        if self.stills:
            text += (
                "图注只写该帧可见的主体和细节。字幕、旁白或相邻镜头提到的人和动作，"
                "不等于这一帧拍到了。背景和推断放正文。"
                "逐张对照原帧或同秒画面笔记，不能只凭秒数配图。"
                "概览帧没拍清或笔记不足时，能回看就补看，仍无把握就舍图。"
                "由你判断哪些画面值得读者亲眼辨认，配图数量由内容决定。"
                "看图能辨认动作、状态、位置、读数、表情或论据时，把对应原片帧放在相关段落旁。"
                "同一对象的两帧能直接看出变化或区别时，优先用双帧对照，连续写两个顶层 "
                "p.still-pair，各自绑定不同的已看秒数，分别指出该帧的可见细节。"
                "每节只选一处双帧或图文并排。普通连续镜头和缩小后看不清的图不要并排。"
                "图注单独一行放在顶层，按画面用途选择类名。"
                '动作、实物、表情与相邻短文互相解释时用 <p class="still-side" '
                'data-source-units="实际帧所在整数秒">一句独立可读的具体说明</p>。'
                "需要单独辨认的特写改用 still-compact 居中，图表、读数或细小文字用 still 通栏。"
                "程序配图。每处只填一个已看到画面的原片秒数，"
                "截去小数，不能用只有声音的位置。放在解释该处问题的正文旁。"
                "自行决定是否需要精看。先看清图表标题、单位和基准，口述与图上口径分开。"
                "跳过没有新增信息的装饰和重复镜头。图注指出该看哪里，离开配图也能理解。"
                "并排时画面要缩小到半栏，确认主体仍看得清。"
                "窄屏图片会移到段后，不写左右方位指代版面。"
            )
        return text
