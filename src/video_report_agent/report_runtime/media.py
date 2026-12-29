import base64
import json
import math
import subprocess
from pathlib import Path

from ..next_report.evidence import Evidence
from .config import CODEX


def observation_source(source, window):
    uid = window["id"]
    return dict(unit_id=uid, quote=source.units[uid]["text"],
                start_ms=int(window["start"] * 1000), end_ms=int(window["end"] * 1000))


def save_observations(session, records):
    data = json.dumps(records, ensure_ascii=False)
    source = Evidence(session.source.transcript, data)
    (session.output / "observations.json").write_text(data)
    session.source = source


def inspection_window(center, lo, hi):
    return dict(
        start=max(lo, center - 5),
        end=min(hi, center + 8),
        frames=[max(lo, min(hi - 0.2, center + dt)) for dt in (-1, 2, 5)],
    )


def duration(video: Path):
    return float(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-of",
                "csv=p=0",
                "-show_entries",
                "format=duration",
                video.resolve(),
            ],
            timeout=15,
        )
    )


def extract(video, start, length=None):
    args = [
        "ffmpeg",
        "-abort_on",
        "empty_output",
        "-xerror",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        str(start),
        "-i",
        video.resolve(),
    ]
    if length is None:
        args += ["-frames:v", "1", "-vf", "scale=512:-2", "-c:v", "mjpeg", "-f", "image2pipe"]
    else:
        args += ["-t", str(length), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", "-f", "mp3"]
    data = subprocess.check_output([*args, "pipe:1"], timeout=45)
    if not data:
        raise ValueError("空音画片段")
    encoded = base64.b64encode(data).decode()
    if length is None:
        return dict(type="input_image", image_url="data:image/jpeg;base64," + encoded, detail="low")
    return dict(type="input_audio", audio_url="data:audio/mpeg;base64," + encoded)


def image_parts(paths):
    if len(paths) > 12:
        raise ValueError("每次最多 12 张附图")
    parts = []
    total = 0
    for path in paths:
        with path.open("rb") as f:
            data = f.read(12 * 1024 * 1024 - total + 1)
        total += len(data)
        if total > 12 * 1024 * 1024:
            raise ValueError("附图总大小超过 12 MiB")
        mime = (
            "jpeg"
            if data.startswith(b"\xff\xd8\xff")
            else "png"
            if data.startswith(b"\x89PNG\r\n\x1a\n")
            else None
        )
        if not mime:
            raise ValueError("仅支持 JPEG 和 PNG")
        parts.append(
            dict(
                type="input_image",
                image_url=f"data:image/{mime};base64," + base64.b64encode(data).decode(),
                detail="low",
            )
        )
    return parts


def frames(video, windows):
    parts = []
    for w in windows:
        for t in w["frames"]:
            parts.append(dict(type="input_text", text=f"{w['id']} 画面 {t:.2f} 秒"))
            parts.append(extract(video, t))
    return parts


def clips(video, windows):
    media = []
    for w in windows:
        a, b = w["start"], w["end"]
        media.append(
            dict(type="input_text", text=f"{w['id']} 原片 {a:.2f} 至 {b:.2f} 秒，先声音后画面")
        )
        media.append(extract(video, a, b - a))
        for t in w["frames"]:
            media.append(dict(type="input_text", text=f"{t:.2f} 秒"))
            media.append(extract(video, t))
    return media


def direct_video(seconds_per_frame=40, sample_seconds=None):
    """Full sound or selected audio plus sparse timestamped images, no ASR."""

    def native(session):
        if not session.native or not session.supports_native:
            raise ValueError("请启用直读模式")
        n = duration(session.video)
        # The subscription transport streams video windows, not inline audio.
        extended = session.provider == CODEX and session.strategy == "agent" and not sample_seconds
        if not 0.1 < n <= (6000 if extended else 1200) or not 5 <= seconds_per_frame <= 300:
            raise ValueError("视频或采样间隔超限")
        if sample_seconds is not None and not 1 <= sample_seconds <= 60:
            raise ValueError("片段长度超限")
        size = 120 if sample_seconds else 180
        stride = seconds_per_frame
        if extended and n > 1200:
            # Retain the complete audio timeline within ten windows and 100 planned frames.
            size = 300 if n <= 3000 else 600
            if seconds_per_frame == 40 and n > 3600:
                stride = 60
        segments = []
        for i in range(math.ceil(n / size)):
            a, b = i * size, min(n, (i + 1) * size)
            if sample_seconds:
                b = min(b, a + sample_seconds)
            if b - a <= 0.1:
                # Do not expose an audio-only tail as an independently visible clip.
                if not sample_seconds:
                    segments[-1]["end"] = b
                break
            uid = f"unit-{i + 1:06d}"
            frames = [t for t in range(a, math.ceil(b), stride) if t < b - 0.1]
            segments.append(dict(id=uid, start=a, end=b, frames=frames))
        if sum(len(w["frames"]) for w in segments) > 100:
            raise ValueError("帧数超限")
        lines = [
            f"[{w['id']} | {w['start']:.3f}–{w['end']:.3f}s] 音画片段（无文字转写）"
            for w in segments
        ]
        session.source = Evidence("\n".join(lines))
        if session.strategy == "agent":
            session.segments = segments
            if session.max_calls > 1:
                return
            for i, w in enumerate(segments, 1):
                w.update(mode="clip", ref=f"av-{i}")
        session.windows.extend(segments)
        session.media = getattr(session.backend, "windows", clips)(session.video, session.windows)
        session.hints.append("只依所附音频和画面写作。按片段编号引用，未看到的过程不可补写。")

    return native


def ocr_available():
    from importlib.util import find_spec

    return all(find_spec(name) is not None for name in ("rapidocr", "onnxruntime"))


def _screen_excerpt(detections, seen, limit=360):
    """Prioritize large type on crowded slides, then restore reading order."""
    from ..transcript_foundation import OCR_MIN_CONFIDENCE

    def size(hit):
        if not hit.points:
            return 0
        x, y = zip(*hit.points)
        return min(max(x) - min(x), max(y) - min(y))

    picked = []
    for index, hit in sorted(enumerate(detections), key=lambda pair: -size(pair[1])):
        word = " ".join(hit.text.split())
        if not word or word in seen or (hit.confidence or 0) < OCR_MIN_CONFIDENCE:
            continue
        length = len(word) + (3 if picked else 0)
        if length <= limit:
            picked.append((index, word))
            seen.add(word)
            limit -= length
    return " · ".join(word for _, word in sorted(picked))


def screen_text(video, windows):
    """Sample at most three instants per selected utterance. Pixels stay on this host."""
    from tempfile import TemporaryDirectory

    from ..transcript_foundation import OcrError, RapidOcrBackend, _recognize

    try:
        engine = RapidOcrBackend()
    except Exception as exc:
        raise OcrError("OCR engine unavailable") from exc
    lines = []
    with TemporaryDirectory() as work:
        frame = Path(work) / "ocr.jpg"
        for window in windows:
            seen = set()
            for second in window["frames"]:
                subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-y",
                        "-ss",
                        str(second),
                        "-i",
                        video.resolve(),
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=1280:1280:force_original_aspect_ratio=decrease",
                        frame,
                    ],
                    check=True,
                    timeout=30,
                    capture_output=True,
                )
                detections = _recognize(engine, frame)
                frame.unlink()
                excerpt = _screen_excerpt(detections, seen)
                if excerpt:
                    lines.append((window["id"], second, excerpt))
    return lines
