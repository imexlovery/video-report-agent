import json
from types import SimpleNamespace

import httpx
import pytest
from yt_dlp.cookies import YoutubeDLCookieJar

from video_report_agent import pipeline, source_access
from video_report_agent.ingest import UrlIngestError


@pytest.mark.parametrize("value,platform", [
    ("BV1aTtb6uE7d", "bilibili"),
    ("分享 https://m.bilibili.com/video/BV1aTtb6uE7d?p=2 复制打开", "bilibili"),
    ("标题 [https://youtu.be/vid_0000001](https://youtu.be/vid_0000001?si=share)", "youtube"),
    ("分享 https://www.youtube.com/shorts/vid_0000001。", "youtube"),
    ("www.youtube.com/watch?v=vid_0000001", "youtube"),
    ("https://www.youtube.com/embed/vid_0000001", "youtube"),
    ("www.douyin.com/video/7696604074514402587", "douyin"),
    ("打开抖音 https://www.douyin.com/jingxuan?modal_id=7696604074514402587", "douyin"),
    ("笔记 https://www.xiaohongshu.com/explore/0123456789abcdef01234567?xsec_token=keep",
     "xiaohongshu"),
])
def test_shared_link_recognition(value, platform):
    assert source_access.platform_key(source_access.resolve_source(value)) == platform


@pytest.mark.parametrize("value", [
    "https://www.douyin.com.evil.test/video/7696604074514402587",
    "https://127.0.0.1/private", "https://www.youtube.com@evil.test/watch?v=vid_0000001",
    "https://youtu.be/vid_0000001 https://youtu.be/vid_0000002",
])
def test_unknown_or_ambiguous_links_are_rejected(value):
    with pytest.raises(UrlIngestError):
        source_access.resolve_source(value)


def test_preflight_never_uses_configured_browser_or_cookie(monkeypatch):
    monkeypatch.setenv("BILIBILI_COOKIE", "secret")
    monkeypatch.setenv("BILIBILI_SUBTITLE_BROWSER", "edge")
    monkeypatch.setattr(source_access, "read_platform_cookies",
                        lambda *a, **kw: pytest.fail("preflight must be anonymous"))
    monkeypatch.setattr("video_report_agent.bilibili_subtitles.read_sessdata",
                        lambda *a: pytest.fail("anonymous preflight must not read SESSDATA"))
    monkeypatch.setattr(source_access.YoutubeDL, "extract_info",
                        lambda *a, **kw: pytest.fail("unexpected media fallback"))
    requests = []

    def respond(self, request, **kwargs):
        requests.append(request)
        path = request.url.path
        if path == "/x/web-interface/view":
            data = dict(bvid="BV1aTtb6uE7d", aid=1, title="Test", pages=[dict(cid=2, duration=1)])
        elif path.endswith("/nav"):
            data = dict(isLogin=False, wbi_img=dict(img_url="a" * 32, sub_url="b" * 32))
        elif path.endswith("/wbi/v2"):
            track = dict(id=1, lan="ai-zh", subtitle_url="https://aisubtitle.hdslb.com/test")
            data = dict(aid=1, cid=2, subtitle=dict(subtitles=[track]))
        elif path.endswith("/subtitle/web/view"):
            return httpx.Response(200, request=request, content=b"\x0a\x00")
        else:
            assert request.url.host == "aisubtitle.hdslb.com"
            body = [{"from": 0, "to": 1, "content": "private"}]
            return httpx.Response(200, request=request, json={"body": body})
        return httpx.Response(200, request=request, json={"code": 0, "data": data})

    monkeypatch.setattr(httpx.Client, "send", respond)
    result = source_access.preflight_source("BV1aTtb6uE7d")
    assert result["subtitles"]["bilibili_ai"]["count"] == 1
    assert any(r.url.host == "aisubtitle.hdslb.com" for r in requests)
    assert all("cookie" not in r.headers for r in requests)
    assert result["available"] and "private" not in json.dumps(result)


def test_preview_does_not_count_as_available_audio(monkeypatch):
    monkeypatch.setattr(source_access, "_subtitle_snapshot", lambda *a: None)
    monkeypatch.setattr(source_access, "_open_media",
                        lambda *a: pytest.fail("preview is not full media"))

    class Downloader:
        def __init__(self, options):
            self.logger = options["logger"]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def add_info_extractor(self, extractor):
            self.extractor = extractor

        def extract_info(self, *a, **kw):
            self.logger.warning("supporter-only video, only the preview will be extracted")
            return {"duration": 30, "formats": [{"url": "https://media.test/preview.mp4"}]}

    monkeypatch.setattr(source_access, "YoutubeDL", Downloader)
    result = source_access.preflight_source("BV1aTtb6uE7d")
    assert not result["available"]
    assert result["access"] == "LOGIN_REQUIRED" and result["audio"] == "PREVIEW_ONLY"


def test_server_pipeline_cannot_fall_back_to_account_cookie(monkeypatch):
    monkeypatch.setattr(source_access, "inspect_source", lambda *a, **kw: (
        {"sources": {}}, YoutubeDLCookieJar(), "LOGIN_REQUIRED", "FAILED",
    ))
    monkeypatch.setattr(source_access, "read_platform_cookies",
                        lambda *a, **kw: pytest.fail("server must not load credentials"))
    with pytest.raises(UrlIngestError) as exc:
        source_access.prepare_source("BV1aTtb6uE7d", allow_login=False)
    assert exc.value.category == "LOGIN_REQUIRED"


def test_youtube_login_retry_passes_cookie_to_subtitle_reader(monkeypatch):
    jar = YoutubeDLCookieJar()
    captured = []

    def captions(source, *, cookies, info, on_metadata):
        captured.append(cookies)
        return {"sources": {"subtitle_track": {"status": "READY", "count": 1}}}

    monkeypatch.setattr(source_access, "fetch_youtube_subtitles", captions)
    monkeypatch.setattr(source_access.YoutubeDL, "extract_info", lambda *a, **kw: {
        "id": "vid_0000001", "title": "Fixture", "duration": 10,
    })
    source = source_access.resolve_source("https://youtu.be/vid_0000001")
    snapshot, result_jar, access, audio = source_access.inspect_source(source, cookies=jar)
    assert captured == [jar] and result_jar is jar
    assert access == "READY" and audio == "SKIPPED"


def test_login_option_is_not_silently_ignored_for_manual_sources(tmp_path):
    with pytest.raises(ValueError, match="仅支持自动选源"):
        pipeline.create_run(tmp_path, "BV1aTtb6uE7d", transcript_mode="auto",
                            transcript_sources=["bilibili_ai"], source_login=True)


def test_local_acquisition_isolates_each_video(tmp_path, monkeypatch):
    def prepare(url, **kw):
        source = source_access.resolve_source(url)
        return source, {"title": source.video_id, "sources": {}}, YoutubeDLCookieJar()

    def download(source, output, *args):
        path = output / "source.mp4"
        if not path.exists():
            path.write_text(source.video_id)
        return SimpleNamespace(media_path=path)

    monkeypatch.setattr(source_access, "prepare_source", prepare)
    monkeypatch.setattr(source_access, "download_source_audio", download)
    paths = []
    for video in ("7696604074514402587", "7681133341692677414"):
        source, snapshot, result = source_access.acquire_source(
            "https://www.douyin.com/video/" + video, tmp_path,
        )
        assert result.media_path.read_text() == source.video_id
        saved = json.loads((result.media_path.parent / "source-material.json").read_text())
        assert saved["video_id"] == source.video_id
        paths.append(result.media_path)
    assert paths[0].parent != paths[1].parent


@pytest.mark.parametrize("url", [
    "https://www.douyin.com/video/7696604074514402587",
    "https://www.xiaohongshu.com/explore/0123456789abcdef01234567?xsec_token=share",
])
def test_platform_pipeline_stops_at_transcript_without_report(tmp_path, monkeypatch, url):
    source = source_access.resolve_source(url)
    snapshot = {"title": "Fixture", "uploader": "Author", "attribution": source.platform,
                "description": "来源简介",
                "duration_ms": 2000, "sources": {"subtitle_track": {
                    "status": "READY", "count": 1,
                    "body": [{"from": 0, "to": 1, "content": "原语言材料", "cue_index": 0}],
                }}}
    monkeypatch.setattr(pipeline, "prepare_source", lambda *a, **kw: (
        source, snapshot, YoutubeDLCookieJar(),
    ))
    for name in ("PiRunner", "transcribe_audio", "download_source_audio"):
        monkeypatch.setattr(pipeline, name, lambda *a, **kw: pytest.fail("must only use subtitles"))
    run = pipeline.create_run(tmp_path, url, transcript_mode="auto", transcript_only=True)
    result = pipeline.generate(run)
    assert result["state"] == "TRANSCRIPT_READY"
    assert json.loads((run / "input.json").read_text())["description"] == "来源简介"
    assert "原语言材料" in (run / "transcript.md").read_text()


@pytest.mark.parametrize('duration,tracks,ready', [
    (6000, ['audio', 'video'], True), (6001, ['audio', 'video'], False),
    (40, ['audio'], False), (40, ['video'], False), (40, ['muxed'], True),
    (40, ['muxed-broken'], False), (40, [], False),
])
def test_original_requires_live_audio_and_video(monkeypatch, duration, tracks, ready):
    from io import BytesIO

    monkeypatch.setattr(source_access, "_subtitle_snapshot",
                        lambda *args: pytest.fail("Do not use captions for original"))
    formats = [dict(format_id=k, url="https://test.invalid/" + k,
                    acodec="none" if k == "video" else "aac",
                    vcodec="none" if k == "audio" else "avc1") for k in tracks]
    monkeypatch.setattr(source_access.YoutubeDL, "extract_info",
                        lambda *a, **kw: dict(duration=duration, formats=formats))

    probes = []

    def probe(self, request):
        probes.append(request.url)
        stream = BytesIO(b"sample")
        stream.headers = {"Content-Type": "text/html" if "broken" in request.url else "video/mp4"}
        return stream

    monkeypatch.setattr(source_access.YoutubeDL, "urlopen", probe)
    data = source_access.prepare_source_result("BV1aTtb6uE7d", original=True)
    if duration > 6000:
        assert probes == []
    assert data["public"]["available"] is ready
    assert bool(data["material"]) is ready
    if ready:
        assert "download_info" not in data["material"]
