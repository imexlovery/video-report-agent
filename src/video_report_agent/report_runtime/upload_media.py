"""Prepare size-checked MP4s in the current writer's temporary workspace."""

import math
import os
import subprocess
import time
from pathlib import Path

from ..failures import RequestDeadline
from ..video_formats import TARGET_BYTES, allow_480
from .playback import DEMUX, InvalidMovie, Movie


def _timeout(limit):
    deadline = os.getenv("VIDEO_REPORT_RUN_DEADLINE")
    if not deadline:
        return limit
    remaining = float(deadline) - time.monotonic() - 120
    if remaining <= 0:
        raise RequestDeadline()
    return min(remaining, limit)


def _ffmpeg(movie, dest, options, seek=0):
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            *DEMUX,
            "-ss",
            str(seek),
            "-i",
            movie.path,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-map_metadata",
            "-1",
            *options,
            dest,
        ],
        check=True,
        timeout=_timeout(1200),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    part = Movie.open(dest)
    if dest.stat().st_size > TARGET_BYTES:
        raise InvalidMovie("处理后的视频仍超过单文件预算")
    return part


def part_count(duration, slots):
    # Each file needs at least one turn. Keep two spare turns for missing
    # evidence, one interrupted read or editing when the caller permits it.
    if duration <= 720 or slots < 2:
        return 1
    return min(math.ceil(duration / 600), max(2, slots - 2))


def _split(movie, folder, slots, count):
    # Use packet positions rather than average bitrate. Leave room before each cut
    # for two seconds of repeated material, then verify each actual muxed file.
    if slots < 2 or movie.path.stat().st_size > TARGET_BYTES * slots:
        return []
    output = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            *DEMUX,
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts_time,pos,flags",
            "-of",
            "csv=p=0",
            movie.path,
        ],
        timeout=_timeout(60),
        stderr=subprocess.DEVNULL,
        text=True,
    )
    keys = [(0.0, 0)]
    for line in output.splitlines():
        row = line.split(",")
        if len(row) >= 3 and "K" in row[2] and row[1].isdigit():
            t, pos = float(row[0]), int(row[1])
            if keys[-1][0] < t < movie.duration - 1 and pos > keys[-1][1]:
                keys.append((t, pos))
    starts = [keys[0]]
    # Balance time even for a highly compressed recording. Do not accept a
    # pathological GOP that would push most of the film into a single turn.
    for i in range(1, count):
        target = i * movie.duration / count
        key = min(keys, key=lambda k: abs(k[0] - target))
        if abs(key[0] - target) > min(30, movie.duration / count / 5):
            return []
        starts.append(key)
    while count == 1 and movie.path.stat().st_size - starts[-1][1] > TARGET_BYTES * 0.98:
        choices = [k for k in keys if 0 < k[1] - starts[-1][1] <= TARGET_BYTES * 0.93]
        if not choices or len(starts) >= slots:
            return []
        # Reserve actual timeline space for the overlap, even for a short high-bitrate clip.
        before_overlap = [k for k in choices if k[0] <= choices[-1][0] - 2]
        starts.append((before_overlap or choices)[-1])
    if len(starts) < 2:
        return []
    parts = []
    for i, (start, _) in enumerate(starts):
        end = min(starts[i + 1][0] + 2, movie.duration) if i + 1 < len(starts) else movie.duration
        options = ["-c", "copy"]
        if end < movie.duration:
            options += ["-t", str(end - start)]
        part = _ffmpeg(movie, folder / f"part-{i}.mp4", options, start)
        if abs(start + part.duration - end) > 0.25:
            raise InvalidMovie("分段时钟偏差过大")
        parts.append((start, part))
    return parts


def prepare_upload(movie, folder: Path, slots, title):
    """No model or upload is started until the entire plan is validated."""
    count = part_count(movie.duration, slots)
    if count == 1 and movie.path.stat().st_size <= TARGET_BYTES:
        return [(0.0, movie)]
    simple = allow_480(title) or min(movie.width, movie.height) < 720
    if count > 1 or not simple:
        try:
            parts = _split(movie, folder, slots, count)
            if parts:
                return parts
        except RequestDeadline:
            raise
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
        for file in folder.glob("part-*.mp4"):
            file.unlink()
    # A failed remux must not silently put the full long movie back into
    # one request. Seek and encode only the requested interval each time.
    parts = []
    for i in range(count):
        start = movie.duration * i / count
        end = min(movie.duration, movie.duration * (i + 1) / count + 2)
        path = folder / f"compressed-{i}.mp4"
        parts.append((start, _transcode(movie, path, simple, start, end - start)))
    return parts


def _transcode(movie, path, simple, start, duration):
    # Reserve ~20 kbps for muxing and 80 kbps for speech. Do not upscale.
    rate = min(8000, int(TARGET_BYTES * 8 / 1000 / duration) - 100)
    width, height = movie.display_size
    edge = min(480 if simple else 720, height, width) // 2 * 2
    scale = f"{edge}:-2" if width < height else f"-2:{edge}"
    try:
        part = _ffmpeg(
            movie,
            path,
            [
                "-t",
                str(duration),
                "-vf",
                f"fps=15,scale={scale}:flags=lanczos",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-preset",
                "veryfast",
                "-threads",
                "6",
                "-b:v",
                f"{rate}k",
                "-maxrate",
                f"{2 * rate}k",
                "-bufsize",
                f"{4 * rate}k",
                "-g",
                "60",
                "-c:a",
                "aac",
                "-ac",
                "1",
                "-ar",
                "32000",
                "-b:a",
                "80k",
            ],
            start,
        )
        if abs(part.duration - duration) > 0.25:
            raise InvalidMovie("压缩后原声时长不符")
        return part
    except subprocess.TimeoutExpired as exc:
        raise RequestDeadline() from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise InvalidMovie("无法在预算内处理原片") from exc
