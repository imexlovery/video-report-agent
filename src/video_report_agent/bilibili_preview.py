"""Bilibili may advertise the full duration but serve only a short MP4."""

import re

from yt_dlp.extractor.bilibili import BiliBiliIE as BaseIE


def locked(video):
    restricted = video.get("is_upower_exclusive") or video.get("is_upower_preview")
    return bool(restricted and not video.get("is_upower_play"))


class BiliBiliIE(BaseIE):
    """One extractor per preflight. Keep access information yt-dlp drops."""

    restricted = False
    full_ms = 0
    preview_label = False

    def __init__(self):
        super().__init__()
        self.lengths = set()

    def _search_json(self, *args, **kwargs):
        result = super()._search_json(*args, **kwargs)
        video = result.get("videoData") if isinstance(result, dict) else None
        if isinstance(video, dict) and locked(video):
            self.restricted = True
            if len(video.get("pages") or []) <= 1:
                self.full_ms = (video.get("duration") or 0) * 1000
        return result

    def extract_formats(self, play_info):
        formats = super().extract_formats(play_info)
        if not formats:
            return formats
        labels = play_info.get("accept_description") or []
        self.preview_label |= any("试看" in str(v) for v in labels)
        # timelength is the catalogue duration, even on preview-only responses.
        parts = play_info.get("durl") or []
        if parts and all(type(p.get("length")) is int and p["length"] > 0 for p in parts):
            self.lengths.add(sum(p["length"] for p in parts))
        else:
            seconds = (play_info.get("dash") or {}).get("duration")
            self.lengths.add(round(seconds * 1000) if type(seconds) in (float, int) else 0)
        return formats

    def preview(self, full_ms):
        if len(self.lengths) != 1:
            return None
        duration = next(iter(self.lengths))
        if 0 < duration < full_ms:
            return {"duration_ms": duration, "full_duration_ms": full_ms}
        return None


def mark_report(html, preview):
    def clock(ms):
        minutes, seconds = divmod(round(ms / 1000), 60)
        return f"{minutes} 分 {seconds:02d} 秒"

    notice = (
        '<div data-preview-notice role="note" style="background:#fff4dc;color:#80400a;'
        'border-left:4px solid #d88619;padding:12px 16px;margin:0 0 20px;'
        'font:15px/1.65 system-ui,sans-serif;border-radius:6px">'
        '<strong>充电专属 · 本报告仅包含试看部分</strong><br>'
        f'原片 {clock(preview["full_duration_ms"])}，'
        f'仅覆盖前 {clock(preview["duration_ms"])}。'
        '</div>'
    )
    target = re.search(r"<main\b[^>]*>", html, re.I) or re.search(r"<body\b[^>]*>", html, re.I)
    if not target:
        raise ValueError("无法标记试看报告")
    return html[:target.end()] + notice + html[target.end():]
