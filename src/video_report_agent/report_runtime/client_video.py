"""Stateless Responses client video reads. The model alone selects media windows."""

import json
import math
import subprocess

from ..failures import RequestDeadline
from ..trace import RunTrace
from . import attempts
from .original import request_summary
from .playback import MAX_FRAMES, Player

VIDEO_ID = "source"
MAX_READ_SECONDS = 240
MAX_BATCH_BYTES = 2560 * 1024
MAX_CONTEXT_SECONDS = 1080
MAX_CONTEXT_FRAMES = 64
MAX_CONTEXT_BYTES = 16 * 1024 * 1024
MAX_STEPS = 6
MAX_BATCH = 8
CALLS = ("video_metadata_call", "video_read_call")


class Rejected(ValueError):
    """Only fixed, safe diagnostics may be returned to the model."""


def _read_error(exc):
    """Classify local media failures without leaking raw exception text."""
    if isinstance(exc, Rejected):
        return str(exc), "rejected"
    if isinstance(exc, subprocess.TimeoutExpired):
        return (
            "Decoder timed out. Try a shorter interval or split audio and frames.",
            "decode_timeout",
        )
    if isinstance(exc, ValueError) and str(exc).startswith("材料过大"):
        return (
            "Encoded media exceeds batch or context byte limit. "
            "Use a shorter interval, smaller frames, or split audio and frames.",
            "media_size_limit",
        )
    if isinstance(exc, ValueError) and str(exc).startswith(
        ("片尾已没有画面", "画面时间重复", "该时间点没有可解码画面", "画面时间无法对齐")
    ):
        return (
            "Requested frame timestamp unavailable in range. "
            "Try an earlier or shorter interval.",
            "frame_unavailable",
        )
    if isinstance(exc, ValueError) and str(exc).startswith("未能读全指定音轨"):
        return (
            "Audio clip could not be decoded completely. Try a shorter interval.",
            "audio_decode_error",
        )
    if isinstance(exc, subprocess.CalledProcessError):
        return (
            "FFmpeg failed to decode this request. "
            "Try a shorter interval, smaller frames, or split audio and frames.",
            "decode_error",
        )
    if isinstance(exc, OSError):
        return (
            "Media I/O error while reading this window. Retry with a shorter interval.",
            "io_error",
        )
    return "Cannot decode. Try a shorter interval, smaller frames or lower fps.", "decode_error"


def _number(value, maximum):
    if type(value) not in (int, float) or not 0 <= value <= maximum:
        raise Rejected("Invalid number or interval. Use the original video timeline.")
    return value


def _dimensions(options, movie):
    # Only validated integers may enter a filter. Apply source crop before scale.
    width, height = movie.display_size
    filters = []
    crop = options.get("crop")
    if crop is not None:
        if not isinstance(crop, dict):
            raise Rejected("Invalid crop.")
        x, y, w, h = (crop.get(key) for key in ("x", "y", "width", "height"))
        if not all(type(v) is int for v in (x, y, w, h)) or not (
            0 <= x < x + w <= width and 0 <= y < y + h <= height
        ):
            raise Rejected("Crop must fit the source frame.")
        filters.append(f"crop={w}:{h}:{x}:{y}:exact=1")
        width, height = w, h
    size = options.get("size")
    if size is not None:
        if not isinstance(size, dict):
            raise Rejected("Invalid frame size.")
        width, height = size.get("width"), size.get("height")
    if not all(type(v) is int and 1 <= v <= 1920 for v in (width, height)):
        raise Rejected("Request a smaller frame size, at most 1920 pixels per side.")
    filters.append(f"scale={width}:{height}")
    return width, height, ",".join(filters)


def _plan(call, movie):
    start = _number(call.get("start_seconds", 0), movie.duration)
    end = min(_number(call.get("end_seconds", movie.duration), 86400), movie.duration)
    modes = call.get("modalities")
    if (
        start >= end
        or not isinstance(modes, list)
        or not 1 <= len(modes) <= 2
        or any(m not in ("audio", "frames") for m in modes)
    ):
        raise Rejected("Invalid interval or modalities.")
    audio = "audio" in modes
    if audio and not 0.1 <= end - start <= MAX_READ_SECONDS:
        raise Rejected("Request between 0.1 and 240 seconds of audio per call.")
    args = dict(start=start, end=end, audio=audio, replay=True, at=[])
    transform = None
    details = dict(start=start, end=end, requested=sorted(set(modes)))
    if "frames" in modes:
        options = call.get("frames")
        if not isinstance(options, dict) or not options.get("fps"):
            raise Rejected("Specify frames.fps for frame reads.")
        fps = _number(options["fps"], 240)
        count = math.ceil((end - start) * fps)
        if not 1 <= count <= MAX_FRAMES:
            raise Rejected("Request at most 48 frames. Lower fps or shorten the interval.")
        width, height, transform = _dimensions(options, movie)
        if count * width * height > 32_000_000:
            raise Rejected("Request fewer or smaller frames.")
        args["at"] = [start + i / fps for i in range(count) if start + i / fps < end]
        details.update(fps=fps, width=width, height=height, cropped=bool(options.get("crop")))
    return args, transform, details


class ClientTurn:
    """One in-memory tool loop. No data URLs, item IDs or reasoning in receipts."""

    def __init__(self, session, name, prompt):
        self.session = session
        self.name = name
        self.socket = None
        self.player = Player(session.original.movie, byte_limit=MAX_CONTEXT_BYTES)
        self.player.remaining = MAX_CONTEXT_SECONDS
        self.history = [
            dict(
                role="user",
                content=[
                    dict(type="input_video_reference", execution="client", video_id=VIDEO_ID),
                    dict(type="input_text", text=prompt),
                ],
            )
        ]
        self.ids = set()
        self.pending = []
        self.steps = 0
        self.frames = 0
        self.batch_audio = 0
        self.empty_batches = 0
        self.closed = False
        self.closed_retries = 0
        self.more = False

    def check(self):
        if self.session.cancelled():
            raise RuntimeError("任务已取消")
        if attempts.time_left() < 120:
            raise RequestDeadline()

    def configure(self, payload):
        payload.update(
            input=self.history,
            include=["reasoning.encrypted_content"],
            tools=[dict(type="video_read", execution="client")],
            tool_choice="none" if self.closed else ("auto" if self.steps else "required"),
        )

    def _read(self, call):
        self.check()
        movie = self.player.movie
        if call["type"] == "video_metadata_call":
            if not 0 < movie.fps <= 1000:
                raise Rejected("Source frame rate unavailable.")
            width, height = movie.display_size
            return dict(
                duration_seconds=movie.duration,
                width=width,
                height=height,
                source_fps=movie.fps,
                has_audio=True,
            ), None
        args, transform, details = _plan(call, movie)
        if args["audio"] and self.batch_audio + args["end"] - args["start"] > MAX_READ_SECONDS:
            raise Rejected("This batch allows 240 seconds of audio in total. Continue next step.")
        if self.player.sent >= MAX_CONTEXT_BYTES:
            raise Rejected("Media budget reached. Save a bookmark and continue next turn.")
        if self.frames + len(args["at"]) > MAX_CONTEXT_FRAMES or (
            args["audio"] and args["end"] - args["start"] > self.player.remaining
        ):
            raise Rejected("Context full. Save a timestamped bookmark and continue next turn.")
        result = self.player.watch(args, client=True, transform=transform, check=self.check)

        meta = json.loads(result["content"][0]["text"])
        output = {}
        frames = []
        for item in result["content"]:
            if item["type"] == "audio":
                output["audio"] = dict(
                    start_seconds=args["start"], audio_url="data:audio/mp4;base64," + item["data"]
                )
            if item["type"] == "image":
                frames.append(
                    dict(
                        timestamp_seconds=meta["frames"][len(frames)],
                        image_url="data:image/jpeg;base64," + item["data"],
                    )
                )
        if frames:
            output["frames"] = frames
        if args["audio"]:
            self.batch_audio += args["end"] - args["start"]
        self.frames += len(frames)
        read = dict(**details, status="ok", frames=meta["frames"], audio=meta["audio"])
        return output, read

    def _fulfill(self, call, record):
        before = self.player.sent
        row = dict(type=call["type"], **request_summary(call, time_limit=86400))
        trace = RunTrace(self.session.trace_root or self.session.output)
        with trace.span("video_read", operation=record["name"], redact_error=True) as span:
            try:
                output, read = self._read(call)
                if read:
                    self.pending.append(read)
                    row.update(read)
                row.update(status="ok", encoded_bytes=self.player.sent - before)
            except RequestDeadline:
                raise
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                output, kind = _read_error(exc)
                row.update(status="rejected", reason=output, error_kind=kind)
            span.update(
                {k: v for k, v in row.items() if k not in ("type", "status")},
                tool_type=row["type"], outcome=row["status"],
            )
        record["client_video"]["tools"].append(row)
        reply = dict(
            type=call["type"] + "_output",
            execution="client",
            call_id=call["call_id"],
            output=output,
        )
        if call["type"] == "video_read_call":
            reply["status"] = "completed"
        return reply

    def _reject(self, call, record, message, error_kind):
        row = dict(
            type=call["type"],
            **request_summary(call, time_limit=86400),
            status="rejected",
            reason=message,
            error_kind=error_kind,
        )
        trace = RunTrace(self.session.trace_root or self.session.output)
        with trace.span("video_read", operation=record["name"], redact_error=True) as span:
            span.update(
                {k: v for k, v in row.items() if k not in ("type", "status")},
                tool_type=row["type"], outcome=row["status"],
            )
        record["client_video"]["tools"].append(row)
        reply = dict(
            type=call["type"] + "_output",
            execution="client",
            call_id=call["call_id"],
            output=message,
        )
        if call["type"] == "video_read_call":
            reply["status"] = "completed"
        return reply

    def accept(self, result, record):
        """Only the next completed exchange acknowledges delivered media."""
        output = result.pop("client_output")
        if any(item["type"] not in (*CALLS, "reasoning", "message") for item in output):
            raise ValueError("原片返回了未授权的工具")
        calls = [item for item in output if item["type"] in CALLS]
        for call in calls:
            key = call.get("call_id")
            status = call.get(
                "status", "completed" if call["type"] == "video_metadata_call" else None
            )
            if (
                status != "completed"
                or call.get("execution") != "client"
                or call.get("video_id") != VIDEO_ID
                or call.get("file_id") is not None
                or not isinstance(key, str)
                or not key
                or key in self.ids
            ):
                raise ValueError("无效原片工具请求")
            self.ids.add(key)
        result["video_reads"], self.pending = self.pending, []
        if not calls:
            self.more = False
            return
        if self.closed:
            message = "Reading phase is closed. Do not call video_read; submit or bookmark now."
            replies = [self._reject(call, record, message, "turn_closed") for call in calls]
            has_text = bool(str(result.get("text") or "").strip())
            if has_text or self.closed_retries >= 1 or self.session.video_extras_left < 1:
                self.more = False
                return
            self.closed_retries += 1
            self.history.extend(output)
            self.history.extend(replies)
            self.history.append(
                dict(
                    role="user",
                    content=(
                        "本轮取材已结束，不再执行读片工具。"
                        "请直接交稿或用 bookmark 保存时间笔记。"
                    ),
                )
            )
            self.steps += 1
            self.more = True
            return
        self.more = True
        self.history.extend(output)
        self.batch_audio = 0
        self.player.byte_limit = min(MAX_CONTEXT_BYTES, self.player.sent + MAX_BATCH_BYTES)
        allowed, overflow = calls[:MAX_BATCH], calls[MAX_BATCH:]
        for call in allowed:
            self.history.append(self._fulfill(call, record))
        if overflow:
            message = (
                f"This batch allows at most {MAX_BATCH} tool calls. "
                f"Only the first {MAX_BATCH} were processed; request the rest in the next step."
            )
            for call in overflow:
                self.history.append(self._reject(call, record, message, "batch_limit"))
        if self.pending:
            self.empty_batches = 0
        elif any(c["type"] == "video_read_call" for c in allowed):
            self.empty_batches += 1
        self.steps += 1
        self.closed = (
            self.steps >= MAX_STEPS
            or self.session.video_extras_left <= 1
            or self.empty_batches >= 2
            or self.player.sent >= MAX_CONTEXT_BYTES
            or (self.player.remaining < 1 and self.frames >= 3)
        )
        if self.closed:
            can_continue = self.session.video_extras_left > 1 and (
                self.session.turns_used < self.session.max_calls
            )
            instruction = (
                "本轮取材结束。材料充分就交稿，仍需取材可用 bookmark 保留时间笔记与待核问题。"
                if can_continue else "读片预算已用完，禁用 bookmark 和 reopen。请提交。"
            )
            self.history.append(
                dict(
                    role="user",
                    content=instruction + "不要把失败的读取当成证据。",
                )
            )

    def run(self, prompt, media, limit, stage=None):
        if self.session.video_transport == "websocket":
            from .video_socket import ResponseSocket

            self.socket = ResponseSocket()
        try:
            return self._run(prompt, media, limit, stage)
        finally:
            if self.socket:
                self.socket.close()

    def _run(self, prompt, media, limit, stage=None):
        s = self.session
        batch = [dict(media[0], client_turn=self)]
        retry_of = None
        while True:
            self.check()
            if not self.steps and not retry_of and s.video_extras_left < 1:
                raise ValueError("原片读取调用预算耗尽")

            name = self.name if not self.steps else f"{self.name}-read-{self.steps}"
            if retry_of:
                name += "-retry"
            try:
                text = s._attempt(name, prompt, batch, limit, stage=stage, retry_of=retry_of)
            except Exception:
                last = s.calls[-1] if s.calls else {}
                if not (
                    s.hosted
                    and s.trace_root
                    and last.get("name") == name
                    and last.get("stream_interrupted")
                    and s.video_extras_left >= (1 if self.closed else 2)
                    and not any("retry_of" in c for c in s.calls)
                    and not s.cancelled()
                    and attempts.time_left() >= 120
                ):
                    raise
                retry_of = len(s.calls)
                continue
            if not self.more:
                return text
            retry_of = None
