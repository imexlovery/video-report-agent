"""Synthetic platform responses, real yt-dlp, preparation and cache handling."""
import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from yt_dlp.extractor.bilibili import BiliBiliIE

from video_report_agent import source_access as access
from video_report_agent.bilibili_subtitles import BilibiliSubtitles
from video_report_agent.reuse import cache_key

BV = "BV1aTtb6uE7d"


@pytest.fixture
def platform(monkeypatch):
    video = dict(bvid=BV, aid=123, cid=45, title="Fixture", duration=1800,
                 is_upower_exclusive=True, is_upower_preview=True, is_upower_play=False,
                 pages=[dict(cid=45, duration=1800)])
    play = dict(timelength=1800000, quality=32, accept_description=["清晰 480P"],
                durl=[dict(length=425000, url="https://media.test/video.mp4", size=12345)])
    monkeypatch.setattr(BilibiliSubtitles, "_json", lambda *a, **kw: video)
    monkeypatch.setattr(BilibiliSubtitles, "tracks", lambda *a: ([], False, []))
    monkeypatch.setattr(BiliBiliIE, "_download_webpage_handle", lambda self, url, *a, **kw: (
        "window.__INITIAL_STATE__=" + json.dumps({"videoData": video}), SimpleNamespace(url=url)))
    monkeypatch.setattr(BiliBiliIE, "_download_json", lambda *a, **kw: {})
    monkeypatch.setattr(BiliBiliIE, "_download_playinfo", lambda *a, **kw: play)

    def media(*args):
        stream = BytesIO(b"mp4")
        stream.headers = {"Content-Type": "video/mp4"}
        return stream

    monkeypatch.setattr(access.YoutubeDL, "urlopen", media)
    return video, play


@pytest.mark.parametrize("original", [False, True])
@pytest.mark.parametrize("label", ["清晰 480P", "试看"])
def test_playable_preview(platform, original, label):
    platform[1]["accept_description"] = [label]
    data = access.prepare_source_result(BV, original=original)
    public = data["public"]
    assert public["available"] and public["duration"] == 425
    assert public["preview"] == {"full_duration_ms": 1800000, "duration_ms": 425000}
    assert data["material"]["snapshot"]["preview"] == public["preview"]
    assert "media.test" not in json.dumps(public)


def test_locked_captions_cannot_skip_media_check(platform, monkeypatch):
    fetch = BilibiliSubtitles.fetch

    def captions(self, *args, **kwargs):
        snapshot = fetch(self, *args, **kwargs)
        snapshot["sources"] = {"subtitle_track": {"status": "READY", "body": [{"to": 1800}]}}
        return snapshot

    monkeypatch.setattr(BilibiliSubtitles, "fetch", captions)
    data = access.prepare_source_result(BV)
    assert data["public"]["duration"] == 425
    assert not any(s["status"] == "READY" for s in data["material"]["snapshot"]["sources"].values())


@pytest.mark.parametrize("length", [None, 0, -1, 1800000])
def test_unverified_preview_not_billed(platform, length):
    platform[1]["durl"][0]["length"] = length
    assert access.prepare_source_result(BV)["material"] is None


def test_preview_flag_without_exclusive_field(platform):
    del platform[0]["is_upower_exclusive"]
    assert access.preflight_source(BV)["duration"] == 425


def test_locked_no_media(platform):
    platform[0]["is_upower_preview"] = False
    platform[1]["durl"] = []
    assert not access.preflight_source(BV)["available"]


@pytest.mark.parametrize("exclusive", [False, True])
def test_full_access(platform, exclusive):
    platform[0].update(is_upower_exclusive=exclusive, is_upower_play=True)
    platform[1]["durl"][0]["length"] = 1800000
    p = access.preflight_source(BV)
    assert p["available"] and "preview" not in p and p["duration"] == 1800


@pytest.mark.parametrize("kind", ["download", "asr", "transcript"])
def test_cache_separates_access(kind):
    meta = dict(video_id=BV)
    assert len({cache_key(kind, meta), *(
        cache_key(kind, dict(meta, preview={"full_duration_ms": 1800000, "duration_ms": ms}))
        for ms in (420000, 450000)
    )}) == 3


def test_changed_preview_refuses_download(platform, tmp_path, monkeypatch):
    prepared = access.prepare_source_result(BV)["material"]
    prepared["prepared_at"] = 0
    platform[1]["durl"][0]["length"] = 310000
    monkeypatch.setattr(access, "_download_video", lambda *a, **kw: pytest.fail("changed quote"))
    with pytest.raises(access.UrlIngestError, match="试看范围"):
        access.download_preview(access.resolve_source(BV), tmp_path, prepared["snapshot"], prepared)


@pytest.mark.parametrize("original", [False, True])
def test_mismatched_download_fails_before_delivery(platform, tmp_path, monkeypatch, original):
    material = access.prepare_source_result(BV, original=original)["material"]

    def download(*args, **kw):
        assert "webpage_url" not in kw["resolved_info"]
        assert kw["resolved_info"]["duration"] == 425
        assert kw["original"] is original
        return SimpleNamespace(media_path=tmp_path / "mock.mp4")

    monkeypatch.setattr(access, "_download_video", download)
    monkeypatch.setattr("video_report_agent.audio.probe_media_duration_ms", lambda p: 100000)
    with pytest.raises(access.UrlIngestError, match="时长不符"):
        access.download_preview(access.resolve_source(BV), tmp_path, material["snapshot"],
                                material, original=original)


def test_preview_report_header():
    from video_report_agent.bilibili_preview import mark_report

    marked = mark_report('<body><main class="paper"><h1>Title</h1></main></body>',
                         {"full_duration_ms": 1800000, "duration_ms": 424997})
    assert "原片 30 分 00 秒" in marked and "前 7 分 05 秒" in marked
    assert marked.index("仅包含试看部分") < marked.index("<h1>")


def test_no_full_duration_before_preview_quote(platform):
    updates = []
    access.prepare_source_result(BV, on_metadata=updates.append)
    assert [item["duration"] for item in updates] == [425]
