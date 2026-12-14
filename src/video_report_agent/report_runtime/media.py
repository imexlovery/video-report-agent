import base64
import math
import subprocess
from pathlib import Path

from ..next_report.evidence import Evidence
from . import ASTRA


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
        if not session.native or session.model != ASTRA:
            raise ValueError("请启用直读模式")
        n = duration(session.video)
        if not 0 < n <= 1200 or not 5 <= seconds_per_frame <= 300:
            raise ValueError("视频或采样间隔超限")
        if sample_seconds is not None and not 1 <= sample_seconds <= 60:
            raise ValueError("片段长度超限")
        size = 120 if sample_seconds else 180
        lines = []
        for i in range(math.ceil(n / size)):
            a, b = i * size, min(n, (i + 1) * size)
            if sample_seconds:
                b = min(b, a + sample_seconds)
            uid = f"unit-{i + 1:06d}"
            frames = [t for t in range(a, math.ceil(b), seconds_per_frame) if t < b - 0.1]
            lines.append(f"[{uid} | {a:.3f}–{b:.3f}s] 音画片段（无文字转写）")
            session.windows.append(dict(id=uid, start=a, end=b, frames=frames))
        if sum(len(w["frames"]) for w in session.windows) > 100:
            raise ValueError("帧数超限")
        session.source = Evidence("\n".join(lines))
        session.media = getattr(session.backend, "windows", clips)(session.video, session.windows)
        session.hints.append("只依所附音频和画面写作。按片段编号引用，未看到的过程不可补写。")

    return native
