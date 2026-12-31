"""Validate video sources and supervise bounded media downloads."""

from __future__ import annotations

import json
import math
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit

import httpx

from .audio import UnreadableMediaError, has_audio_track

BILIBILI_HOSTS = frozenset({"bilibili.com", "www.bilibili.com", "m.bilibili.com"})
BILIBILI_SHORT_HOSTS = frozenset({"b23.tv", "bili2233.cn"})
YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"})
_BVID_PATTERN = re.compile(r"BV[0-9A-Za-z]{10}")
_PAGE_PATTERN = re.compile(r"[0-9]+")
_SOURCE_NAME = "source"
MAX_VIDEO_SECONDS = 5 * 60 * 60
DOWNLOAD_CHECK_SECONDS = 30
DOWNLOAD_STALL_SECONDS = 10
DOWNLOAD_BUDGET_SECONDS = 120
_PROGRESS_PREFIX = "vreport-progress:"

CommandRunner = Callable[..., Any]


@dataclass(frozen=True)
class BilibiliSource:
    """The validated public source URL and its stable BVID identity."""

    bvid: str
    page_number: int
    submitted_url: str
    canonical_url: str
    platform = "Bilibili"

    @property
    def video_id(self) -> str:
        return f"bilibili-{self.bvid}-p{self.page_number}"

    @property
    def cache_key(self) -> str:
        return f"{self.bvid}/P{self.page_number}"


@dataclass(frozen=True)
class YouTubeSource:
    external_id: str
    canonical_url: str
    platform = "YouTube"

    @property
    def video_id(self) -> str:
        return "youtube-" + self.external_id


@dataclass(frozen=True)
class DouyinSource:
    external_id: str
    canonical_url: str
    platform = "抖音"

    @property
    def video_id(self) -> str:
        return "douyin-" + self.external_id

    @property
    def public_url(self) -> str:
        return self.canonical_url


@dataclass(frozen=True)
class XiaohongshuSource:
    external_id: str
    canonical_url: str
    platform = "小红书"

    @property
    def video_id(self) -> str:
        return "xiaohongshu-" + self.external_id

    @property
    def public_url(self) -> str:
        return self.canonical_url


@dataclass(frozen=True)
class DownloadResult:
    """Verified yt-dlp output and public metadata."""

    source: BilibiliSource | YouTubeSource | DouyinSource | XiaohongshuSource
    media_path: Path
    info_path: Path
    title: str
    uploader: str
    attribution: str
    command: tuple[str, ...]


class UrlIngestError(RuntimeError):
    def __init__(self, category: str, message: str):
        self.category = category
        super().__init__(message)


class NoAudioTrackError(UrlIngestError):
    def __init__(self):
        super().__init__("NO_AUDIO_TRACK", "未获取到音轨。请重试或换用有声音或字幕的视频。")


def _parse_bilibili_url(value: object) -> tuple[str, str, int, str]:
    if not isinstance(value, str):
        raise UrlIngestError("URL_INVALID", "url must be a string")
    submitted_url = value.strip()
    # Bilibili's copied share text prefixes the link with a bracketed title.
    link = re.sub(r"^【.*】\s*", "", submitted_url, count=1, flags=re.DOTALL).strip()
    markdown_link = re.fullmatch(r"\[[^\]\r\n]*\]\(((?:https://|www\.)[^\s()]+)\)", link)
    if markdown_link:
        link = markdown_link.group(1)
    if link.startswith("www."):
        link = "https://" + link
    if any(link.startswith(f"https://{host}/") for host in BILIBILI_SHORT_HOSTS):
        short = urlsplit(link)
        if not re.fullmatch(r"/[A-Za-z0-9]+/?", short.path) or short.fragment:
            raise UrlIngestError("URL_INVALID", "无效的 Bilibili 短链接")
        try:
            response = httpx.get(link, follow_redirects=False, timeout=10)
        except httpx.HTTPError as exc:
            raise UrlIngestError(
                "URL_RESOLVE_FAILED", "Bilibili 短链接解析失败，请稍后重试或粘贴完整视频链接"
            ) from exc
        if response.status_code not in {301, 302, 303, 307, 308}:
            raise UrlIngestError("URL_RESOLVE_FAILED", "Bilibili 短链接未返回视频地址")
        # Validate the redirect below before any request to its destination.
        link = response.headers.get("location", "")
    elif _BVID_PATTERN.fullmatch(link):
        link = f"https://www.bilibili.com/video/{link}/"
    try:
        parsed = urlsplit(link)
        hostname = parsed.hostname.lower() if parsed.hostname else None
        port = parsed.port
    except ValueError as exc:
        raise UrlIngestError("URL_INVALID", "url is not a valid HTTPS Bilibili URL") from exc
    if parsed.scheme != "https" or hostname not in BILIBILI_HOSTS:
        raise UrlIngestError("URL_INVALID", "url must use HTTPS and a Bilibili host")
    if parsed.username or parsed.password or port is not None:
        raise UrlIngestError("URL_INVALID", "url must not include credentials or a port")
    if parsed.fragment:
        raise UrlIngestError("URL_INVALID", "url must not include a fragment")
    match = re.fullmatch(rf"/video/({_BVID_PATTERN.pattern})/?", parsed.path)
    if match is None:
        raise UrlIngestError("URL_INVALID", "url must use /video/<BVID>")
    bvid = match.group(1)
    page_values = [
        query_value
        for key, query_value in parse_qsl(parsed.query, keep_blank_values=True)
        if key == "p"
    ]
    if len(page_values) > 1 or (page_values and _PAGE_PATTERN.fullmatch(page_values[0]) is None):
        raise UrlIngestError("URL_INVALID", "p must be one positive page number")
    page_number = int(page_values[0]) if page_values else 1
    if page_number < 1:
        raise UrlIngestError("URL_INVALID", "p must be one positive page number")
    canonical_url = f"https://www.bilibili.com/video/{bvid}/"
    if page_values:
        canonical_url += f"?p={page_number}"
    return submitted_url, bvid, page_number, canonical_url


def clean_bilibili_url(value: object) -> str:
    """Keep the BVID and an optional numeric page, dropping other URL data."""

    return _parse_bilibili_url(value)[3]


def validate_bilibili_url(value: object) -> BilibiliSource:
    """Validate a public BV URL, resolving supported share short links when necessary."""

    submitted_url, bvid, page_number, canonical_url = _parse_bilibili_url(value)
    return BilibiliSource(
        bvid=bvid,
        page_number=page_number,
        submitted_url=submitted_url,
        canonical_url=canonical_url,
    )


def validate_source_url(
    value: str, *, allow_youtube: bool = False,
) -> BilibiliSource | YouTubeSource:
    if allow_youtube:
        try:
            parsed = urlsplit(value.strip())
            host = parsed.hostname
        except ValueError as exc:
            raise UrlIngestError("URL_INVALID", "请输入有效的视频链接。") from exc
        if host in YOUTUBE_HOSTS:
            video = None
            if parsed.path == "/watch" and host != "youtu.be":
                ids = [v for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k == "v"]
                if len(ids) == 1:
                    video = ids[0]
            else:
                prefix = ("/" if host == "youtu.be" else next(
                    (part for part in ("/shorts/", "/embed/", "/live/")
                     if parsed.path.startswith(part)), None,
                ))
                if prefix and parsed.path.startswith(prefix):
                    video = parsed.path[len(prefix):].removesuffix("/")
            if (
                parsed.scheme != "https" or parsed.netloc.lower() != host
                or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video or "")
            ):
                raise UrlIngestError("URL_INVALID", "请输入 YouTube 单视频的 HTTPS 链接。")
            return YouTubeSource(video, "https://www.youtube.com/watch?v=" + video)
    return validate_bilibili_url(value)


def subtitle_snapshot_name(video_id: str) -> str:
    return video_id.split("-", 1)[0] + "-subtitles.json"


def validate_duration(duration, *, invalid_message="无法确认视频时长，不能处理此视频。"):
    if (
        isinstance(duration, bool) or not isinstance(duration, (int, float))
        or not math.isfinite(duration) or duration <= 0
    ):
        raise UrlIngestError("VIDEO_DURATION_INVALID", invalid_message)
    if duration > MAX_VIDEO_SECONDS:
        raise UrlIngestError("VIDEO_TOO_LONG", "单个视频最长支持 5 小时。")
    return duration


def probe_bilibili_video(
    source: BilibiliSource, *, runner: CommandRunner | None = None,
) -> dict:
    """Read the selected part's metadata without downloading media or writing files."""
    executable = shutil.which("yt-dlp")
    if executable is None:
        raise UrlIngestError("VIDEO_METADATA_UNAVAILABLE", "视频时长查询暂不可用。")
    command = [
        executable, "--ignore-config", "--no-playlist", "--skip-download",
        "--dump-single-json", "--socket-timeout", "15", "--retries", "0",
        source.canonical_url,
    ]
    try:
        result = (runner or subprocess.run)(
            command, capture_output=True, text=True, check=False, shell=False, timeout=45,
        )
        if result.returncode != 0:
            raise ValueError("metadata command failed")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict) or payload.get("_type") in {"playlist", "multi_video"}:
            raise ValueError("expected a single video part")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise UrlIngestError(
            "VIDEO_METADATA_UNAVAILABLE", "无法查询视频时长，请稍后重试。",
        ) from exc
    duration = validate_duration(payload.get("duration"))
    return {
        "bvid": source.bvid, "page_number": source.page_number,
        "video_id": source.video_id, "url": source.canonical_url,
        "title": str(payload.get("title") or source.bvid), "duration": duration,
    }


def _safe_download_line(line: str) -> str:
    return re.sub(r"https?://[^\s\"'<>]+", "[media-url]", line)


def _download_needs_switch(progress: dict, now: float, last_change: float) -> bool:
    if progress.get("status") == "finished":
        return False
    if now - last_change >= DOWNLOAD_STALL_SECONDS:
        return True
    downloaded = progress.get("downloaded_bytes") or 0
    total = progress.get("total_bytes") or progress.get("total_bytes_estimate") or 0
    downloaded = downloaded if isinstance(downloaded, (int, float)) else 0
    total = total if isinstance(total, (int, float)) else 0
    eta = progress.get("eta")
    return not ((total and downloaded / total >= 0.9) or (
        isinstance(eta, (int, float)) and 0 <= eta <= DOWNLOAD_CHECK_SECONDS
    ))


def _run_download(command: list[str], run_dir: Path, runner: CommandRunner | None, *,
                  deadline: float | None = None, attempt_offset: int = 0,
                  attempts: int = 2) -> Any:
    if deadline is None:
        deadline = time.monotonic() + DOWNLOAD_BUDGET_SECONDS
    # The injected runner is retained for callers testing output validation.
    if runner is not None:
        try:
            result = runner(command, capture_output=True, text=True, check=False,
                            shell=False, timeout=max(0.001, deadline - time.monotonic()))
        except (OSError, subprocess.SubprocessError) as exc:
            raise UrlIngestError(
                "DOWNLOAD_ERROR", "视频下载失败，请稍后重试或联系管理员。"
            ) from exc
        (run_dir / "download.log").write_text(_safe_download_line(str(result.stderr)))
        return result

    with (run_dir / "download.log").open("a", encoding="utf-8", buffering=1) as log:
        for attempt in range(attempt_offset, attempt_offset + attempts):
            if time.monotonic() >= deadline:
                break
            mode = "backup-or-reparse" if attempt else "primary"
            log.write(f"[download] attempt={attempt + 1} mode={mode}\n")
            worker = [sys.executable, "-m", "video_report_agent.download_worker",
                      str(attempt), *command[1:]]
            lines: queue.Queue = queue.Queue()
            stdout, stderr = [], []
            progress = {}
            last_bytes = 0
            started = last_change = time.monotonic()
            next_check = started + DOWNLOAD_CHECK_SECONDS
            reason = None
            try:
                process = subprocess.Popen(worker, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           text=True, bufsize=1)
            except OSError as exc:
                raise UrlIngestError(
                    "DOWNLOAD_ERROR", "视频下载暂不可用，请稍后重试或联系管理员。"
                ) from exc

            def read_lines(pipe, stream):
                for line in pipe:
                    lines.put((stream, line))
                lines.put((stream, None))

            threads = [threading.Thread(target=read_lines, args=(pipe, stream), daemon=True)
                       for pipe, stream in ((process.stdout, "stdout"), (process.stderr, "stderr"))]
            for thread in threads:
                thread.start()
            closed = 0
            try:
                while closed < 2 or process.poll() is None:
                    now = time.monotonic()
                    if now >= deadline:
                        reason = "total-budget-exhausted"
                        break
                    if now >= next_check:
                        switch = _download_needs_switch(progress, now, last_change)
                        action = "switch" if switch and attempt == 0 else "continue"
                        log.write(
                            f"[download] checkpoint attempt={attempt + 1} action={action}\n"
                        )
                        if switch and attempt == 0:
                            reason = "slow-or-stalled"
                            break
                        next_check = now + DOWNLOAD_CHECK_SECONDS
                    try:
                        stream, line = lines.get(timeout=min(0.1, max(0.001, deadline - now)))
                    except queue.Empty:
                        continue
                    if line is None:
                        closed += 1
                        continue
                    if line.startswith(_PROGRESS_PREFIX):
                        try:
                            progress = json.loads(line[len(_PROGRESS_PREFIX):])
                        except ValueError:
                            continue
                        downloaded = progress.get("downloaded_bytes") or 0
                        if downloaded != last_bytes or progress.get("status") == "finished":
                            last_bytes, last_change = downloaded, now
                        # This template contains only status, bytes, ETA and speed.
                        log.write(line)
                    else:
                        safe = _safe_download_line(line)
                        (stdout if stream == "stdout" else stderr).append(safe)
                        if stream == "stderr":
                            log.write(safe)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                for thread in threads:
                    thread.join(timeout=1)
                process.stdout.close()
                process.stderr.close()
            completed = subprocess.CompletedProcess(worker, process.returncode,
                                                    "".join(stdout), "".join(stderr))
            log.write(
                f"[download] attempt={attempt + 1} returncode={process.returncode} "
                f"reason={reason or 'exited'}\n"
            )
            if reason == "total-budget-exhausted":
                break
            if reason is None and completed.returncode in (0, 101):
                return completed
            if attempt + 1 < attempt_offset + attempts:
                log.write("[download] retry=1 use-platform-backup-or-reparse\n")
            else:
                return completed
        log.write("[download] stopped reason=total-budget-exhausted\n")
    raise UrlIngestError("DOWNLOAD_ERROR", "视频下载超时，请稍后重试；如果反复失败，请联系管理员。")


def _inside(path: Path, root: Path, *, category: str, message: str) -> Path:
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise UrlIngestError(category, message) from exc
    return resolved_path


def _printed_media_path(stdout: object, download_dir: Path) -> Path:
    if not isinstance(stdout, str):
        raise UrlIngestError("DOWNLOAD_ERROR", "yt-dlp did not report a media path")
    for line in reversed(stdout.splitlines()):
        candidate_text = line.strip()
        if not candidate_text:
            continue
        candidate = Path(candidate_text)
        if not candidate.is_absolute():
            candidate = download_dir / candidate
        if candidate.name.startswith(f"{_SOURCE_NAME}.") and candidate.name != "source.info.json":
            return candidate
    raise UrlIngestError("DOWNLOAD_ERROR", "yt-dlp did not report a media path")


def _metadata(
    info_path: Path, source: BilibiliSource | YouTubeSource | DouyinSource | XiaohongshuSource,
) -> tuple[str, str, str]:
    try:
        payload = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UrlIngestError("DOWNLOAD_ERROR", "yt-dlp metadata is unavailable") from exc
    if not isinstance(payload, dict):
        raise UrlIngestError("DOWNLOAD_ERROR", "yt-dlp metadata is invalid")
    validate_duration(payload.get("duration"))
    title = payload.get("title")
    uploader = payload.get("uploader") or payload.get("channel")
    if not isinstance(title, str) or not title.strip():
        raise UrlIngestError("DOWNLOAD_ERROR", "yt-dlp metadata has no title")
    if not isinstance(uploader, str) or not uploader.strip():
        raise UrlIngestError("DOWNLOAD_ERROR", "yt-dlp metadata has no uploader")
    title = title.strip()
    uploader = uploader.strip()
    url = source.public_url if isinstance(source, XiaohongshuSource) else source.canonical_url
    attribution = f"{source.platform}；{uploader}；《{title}》；{url}"
    return title, uploader, attribution


def download_bilibili_video(
    source: BilibiliSource,
    run_dir: Path,
    *,
    runner: CommandRunner | None = None,
    request_subtitles: bool = False,
    audio_only: bool = False,
) -> DownloadResult:
    return _download_video(
        source, run_dir, runner=runner, request_subtitles=request_subtitles, audio_only=audio_only,
    )


def download_original_video(source, run_dir: Path) -> DownloadResult:
    """Fetch both tracks without consulting audio-only transcript caches."""
    return _download_video(source, run_dir, original=True)


def download_youtube_audio(source: YouTubeSource, run_dir: Path, metadata: dict) -> DownloadResult:
    return _download_video(source, run_dir, audio_only=True, media_metadata=metadata)


def download_douyin_video(
    source: DouyinSource, run_dir: Path, metadata: dict, cookie_file: Path,
) -> DownloadResult:
    return _download_video(source, run_dir, media_metadata=metadata, cookie_file=cookie_file)


def _downloaded_path(completed, download_dir, *, original):
    if getattr(completed, "returncode", None) == 101 or (
        not str(getattr(completed, "stdout", "")).strip()
        and "does not pass filter" in str(getattr(completed, "stderr", ""))
    ):
        if original:
            raise UrlIngestError("ORIGINAL_VIDEO_INVALID", "原片理解仅支持 100 分钟以内的视频。")
        raise UrlIngestError(
            "VIDEO_DURATION_INVALID",
            "当前支持的视频最长为 5 小时，请选择不超过 5 小时的视频。",
        )
    if getattr(completed, "returncode", 1) != 0:
        if "HTTP Error 412" in str(getattr(completed, "stderr", "")):
            raise UrlIngestError(
                "DOWNLOAD_ERROR",
                "视频链接已识别，但 Bilibili 拒绝了下载请求（HTTP 412）。"
                "请稍后重试；如果反复失败，请联系管理员。",
            )
        raise UrlIngestError(
            "DOWNLOAD_ERROR", "视频下载失败，请稍后重试；如果反复失败，请联系管理员。"
        )
    media_path = _inside(
        _printed_media_path(getattr(completed, "stdout", None), download_dir),
        download_dir,
        category="DOWNLOAD_ERROR",
        message="downloaded media path is outside the run directory",
    )
    if not media_path.is_file() or media_path.stat().st_size == 0:
        raise UrlIngestError("DOWNLOAD_ERROR", "downloaded media is missing")
    return media_path


def _download_media(command, run_dir, runner, *, require_audio, original, douyin):
    download_dir = run_dir.resolve() / "download"
    if not require_audio:
        completed = _run_download(command, run_dir, runner)
        return _downloaded_path(completed, download_dir, original=original)

    # Douyin labels silent play streams as AAC. Keep one deadline across formats.
    deadline = time.monotonic() + DOWNLOAD_BUDGET_SECONDS
    selectors = [
        "best[format_id^=download_addr]",
        "bestaudio/best[format_id!^=download_addr]",
        "best.2[format_id!^=download_addr]",
    ]
    if not douyin:
        selectors = [None]
    failure = None
    for index, selector in enumerate(selectors):
        if selector:
            command[command.index("-f") + 1] = selector
        if index == 1:
            # A partial file from the first format cannot be resumed as another stream.
            command.insert(1, "--force-overwrites")
        completed = _run_download(
            command, run_dir, runner, deadline=deadline, attempt_offset=index,
            attempts=1 if douyin else 2,
        )
        if completed.returncode and completed.returncode != 101:
            if douyin and index == 0:
                continue
            if failure:
                raise failure
        path = _downloaded_path(completed, download_dir, original=original)
        try:
            if has_audio_track(path):
                return path
            failure = NoAudioTrackError()
        except UnreadableMediaError as exc:
            failure = exc
        path.unlink()
        with (run_dir / "download.log").open("a") as log:
            reason = "no-audio-track" if isinstance(failure, NoAudioTrackError) else "unreadable"
            log.write(f"[download] selector={selector} result={reason}\n")
    raise failure


def _download_video(
    source: BilibiliSource | YouTubeSource | DouyinSource | XiaohongshuSource,
    run_dir: Path, *, runner: CommandRunner | None = None,
    request_subtitles: bool = False, audio_only: bool = False, media_metadata: dict | None = None,
    cookie_file: Path | None = None,
    allow_muxed_audio: bool = False,
    original: bool = False,
    resolved_info: dict | None = None,
) -> DownloadResult:
    """Run the yt-dlp command and verify its run-local output."""

    download_dir = run_dir.resolve() / "download"
    try:
        download_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UrlIngestError("DOWNLOAD_ERROR", "download directory is unavailable") from exc
    # The supervised worker imports yt_dlp in this interpreter. Only an
    # explicitly supplied command runner needs a separate executable.
    executable = shutil.which("yt-dlp") if runner is not None else "yt-dlp"
    if executable is None:
        raise UrlIngestError("DOWNLOAD_ERROR", "yt-dlp is unavailable")
    max_duration = MAX_VIDEO_SECONDS
    if original:
        from .report_runtime.playback import MAX_SECONDS
        max_duration = MAX_SECONDS
    command = [
        executable,
        "--ignore-config",
        "--no-playlist",
        "--match-filter",
        f"duration <= {max_duration}",
        "--break-on-reject",
        "-P",
        str(download_dir),
        "-o",
        "source.%(ext)s",
        "--print",
        "after_move:filepath",
        "--progress", "--newline", "--progress-delta", "2",
        "--progress-template",
        'download:vreport-progress:{"status":%(progress.status)j,'
        '"downloaded_bytes":%(progress.downloaded_bytes|null)j,'
        '"total_bytes":%(progress.total_bytes|null)j,'
        '"total_bytes_estimate":%(progress.total_bytes_estimate|null)j,'
        '"eta":%(progress.eta|null)j,"speed":%(progress.speed|null)j}',
        "--socket-timeout", "10", "--retries", "0", "--fragment-retries", "0",
        "--extractor-retries", "0",
    ]
    if media_metadata is None:
        command.append("--write-info-json")
    else:
        command.append("--no-cache-dir")
    if cookie_file is not None:
        command.extend(["--cookies", str(cookie_file)])
    if audio_only:
        command.extend(["-f", "bestaudio/best" if allow_muxed_audio else "bestaudio"])
    else:
        command.extend(["-S", "res:1080,vcodec:h264,acodec:aac", "--merge-output-format", "mp4"])
    if original:
        command.extend(["--remux-video", "mp4"])
    if request_subtitles:
        command.extend(["--write-subs", "--sub-langs", "all", "--sub-format", "srt/vtt/ass/best"])

    def download():
        return _download_media(
            command, run_dir, runner, require_audio=audio_only or request_subtitles,
            original=original, douyin=isinstance(source, DouyinSource) and audio_only,
        )

    if resolved_info is not None:
        with TemporaryDirectory(prefix="video-report-media-info-") as directory:
            info_file = Path(directory) / "media.json"
            info_file.write_text(json.dumps(resolved_info), encoding="utf-8")
            command.extend(["--load-info-json", str(info_file)])
            media_path = download()
    else:
        command.append(source.canonical_url)
        media_path = download()
    info_path = download_dir / "source.info.json"
    if media_metadata is not None:
        info_path.write_text(json.dumps({
            "duration": media_metadata["duration_ms"] / 1000,
            "title": media_metadata["title"],
            "uploader": media_metadata["uploader"],
        }, ensure_ascii=False), encoding="utf-8")
    if not info_path.is_file():
        raise UrlIngestError("DOWNLOAD_ERROR", "yt-dlp metadata file is missing")
    title, uploader, attribution = _metadata(info_path, source)
    result = DownloadResult(
        source=source,
        media_path=media_path,
        info_path=info_path.resolve(),
        title=title,
        uploader=uploader,
        attribution=attribution,
        command=tuple(command),
    )
    return result
