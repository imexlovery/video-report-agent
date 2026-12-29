"""No API calls. Exercise MP4 decisions, receipt integrity, rendering and cleanup."""

import base64
import io
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from next_fixtures import ASTRA

from video_report_agent.report_runtime import Session, build_session, codex, config
from video_report_agent.report_runtime.__main__ import main
from video_report_agent.report_runtime.original import Original, hosted_reads, local_read
from video_report_agent.report_runtime.playback import Movie, Player, serve

DRAFT = '<h1>试车</h1>\n<p data-source-units="5">绿灯亮起。</p>'
USAGE = {"input_tokens": 40, "cached_input_tokens": 0, "output_tokens": 10}
ORIGIN = "Bilibili；甲；《试车》；https://www.bilibili.com/video/BV1qxn16yEvP/"
READ = dict(start=5, end=10, frames=[5.1, 9.2], audio=[[5, 10]], status="ok")


def test_standalone_entry_and_playback_load_without_pi():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['video_report_agent.pi'] = None; "
            "import video_report_agent.report_runtime.__main__; "
            "import video_report_agent.report_runtime.playback; "
            "import video_report_agent.next_report.standard",
        ],
        check=True,
    )


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected network or subscription call")

    monkeypatch.setattr(httpx.Client, "send", deny)
    monkeypatch.setattr(httpx.AsyncClient, "send", deny)
    monkeypatch.setattr(codex, "login", deny)
    monkeypatch.setattr(config, "login", deny)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")


@pytest.fixture
def movie(tmp_path, monkeypatch):
    file = tmp_path / "demo.mp4"
    file.write_bytes(b"test movie bytes")
    m = Movie(file, 20, 640, 360)
    monkeypatch.setattr(Movie, "open", lambda path: m)
    return m


def session(tmp_path, replies):
    def generate(model, effort, prompt, media, limit):
        raw, receipts = next(replies)
        assert "demo.mp4" not in prompt and "Bilibili" not in prompt
        assert bool(media) == (receipts is not None)
        if media:
            assert len(media) == 1 and media[0]["type"] == "original_mp4"
            assert "movie.watch" in prompt and "data-source-units" in prompt
            assert "原片整数秒数" in prompt and '"action":"clip"' not in prompt
        return dict(
            model=model,
            subscription=True,
            text=raw,
            status="completed",
            usage=USAGE,
            video_reads=receipts or [],
        )

    replies = iter(replies)
    return Session(
        tmp_path / "out",
        generate,
        ASTRA,
        "low",
        native=True,
        strategy="agent",
        provider=config.CODEX,
        max_calls=4,
    )


@pytest.mark.parametrize("edit", [True, False])
def test_original_layout_question_leaves_the_decision_with_one_author(tmp_path, movie, edit):
    long_p = f'<p data-source-units="5">{"车灯发生变化。" * 22}</p>'
    first = DRAFT + "\n<h2>过程</h2>\n" + "\n".join([long_p] * 3)
    reply = '{"action":"submit"}'
    if edit:
        reply = (
            '{"action":"edit","start":4,"end":6,"submit":true}\n'
            '<p class="keyline" data-source-units="5">车灯发生变化。</p>'
        )
    s = session(tmp_path, [(first, [READ]), (reply, None)])
    s.run(None, video=movie.path, original=True)
    assert s.stages[0]["status"] == "layout_feedback"
    assert s.stages[0]["dense_passages"] == 1
    assert s.stages[1]["status"] == "submitted" and len(s.calls) == 2
    assert (s.output / "draft-1.txt").read_text().count("车灯发生变化。") == 66
    assert "交稿预览发现连续长段" in (s.output / "request-2.txt").read_text()
    assert s.original.summary()["audio_seconds"] == 5
    assert ('class="keyline"' in (s.output / "draft.txt").read_text()) is edit


def test_direct_repair_without_another_media_pass(tmp_path, movie):
    s = session(
        tmp_path,
        [
            (DRAFT.replace('"5"', '"15"'), [READ]),
            ('{"action":"edit","start":2,"end":2,"submit":true}\n' + DRAFT.splitlines()[1], None),
        ],
    )
    article = s.run(None, video=movie.path, original=True, attribution=ORIGIN)
    assert article.references == [["unit-000005"]]
    assert s.calls[0]["verified_windows"] == 1
    assert s.stages[0]["status"] == "rejected"
    assert "第 2 行" in (s.output / "request-2.txt").read_text()
    html = (s.output / "report.html").read_text()
    assert "试车" in html and "音画" in html and "Bilibili" in html
    assert "文字稿主来源" not in html and not (s.output / "transcript.md").exists()


def test_original_can_disable_layout_feedback(tmp_path, movie):
    draft = DRAFT + "\n<h2>复盘</h2>" + f'<p data-source-units="5">{"事" * 160}</p>' * 3
    s = session(tmp_path, [(draft, [READ])])
    s.run(None, video=movie.path, original=True, check_layout=False)
    r = json.loads((s.output / "receipt.json").read_text())
    assert not r["check_layout"] and len(r["calls"]) == 1


@pytest.mark.parametrize("reads,missing", [([], "原声和画面"), ([dict(READ, audio=[])], "原声")])
def test_original_retry_checks_both_and_then_validates_references(tmp_path, movie, reads, missing):
    s = session(tmp_path, [
        (DRAFT.replace('"5"', '"15"'), reads),
        ('{"action":"submit"}', [READ]),
        ('{"action":"edit","start":2,"end":2,"submit":true}\n' + DRAFT.splitlines()[1], None),
    ])
    s.run(None, video=movie.path, original=True)
    assert f"补读{missing}" in (s.output / "request-2.txt").read_text()
    assert "第 2 行" in (s.output / "request-3.txt").read_text()
    assert [row["status"] for row in s.stages] == ["rejected", "rejected", "submitted"]


@pytest.mark.parametrize("invalid", ['{"action":"reopen"}', 'not json'])
def test_recovery_after_invalid_action_retains_media_and_complete_draft(tmp_path, movie, invalid):
    draft = "<article>" + DRAFT.replace("h1", "H1") + "</article>"
    sound = [dict(READ, frames=[])]
    s = session(tmp_path, [
        (draft, sound), (invalid, sound), ('{"action":"submit"}', [dict(READ, audio=[])]),
    ])
    s.brief = True
    s.max_calls = 3
    s.run(None, video=movie.path, original=True, check_layout=False)
    prompt = (s.output / "request-3.txt").read_text()
    assert "补读画面" in prompt and "<article><H1>试车</H1>" in prompt
    assert "绿灯亮起" in (s.output / "report.html").read_text()
    assert [r["status"] for r in s.stages] == ["rejected", "rejected", "submitted"]


def test_source_pacing_does_not_assume_local_limits_on_server(movie):
    short = Original(movie, False).instructions(True)
    assert "优先原速" in short and "倍速和回看位置由你选" in short
    long = Movie(movie.path, 5700, 640, 360)
    local = Original(long, False)
    assert "bookmark" in local.instructions(True)
    assert "bookmark" not in local.instructions(True, False)
    server = Original(long, True).instructions(True)
    assert "video_read" in server and "特稿" not in server
    assert "特稿" not in local.instructions(True)
    assert all(x not in server for x in ("movie.watch", "倍速", "excerpt", "ranges"))


@pytest.mark.parametrize("route", ["watch", "client", "server"])
@pytest.mark.parametrize("seconds", [90, 3900])
def test_original_standard_follows_original_order(tmp_path, movie, route, seconds):
    from video_report_agent.next_report.evidence import Evidence
    from video_report_agent.report_runtime.agent import Writer

    hosted, client = route != "watch", route == "client"
    s = Session(
        tmp_path, None, ASTRA, "low", native=True,
        provider=config.RESPONSES if hosted else config.CODEX,
        client_video=client, strategy="agent",
    )
    s.original = Original(Movie(movie.path, seconds, 640, 360), hosted, stills=True, client=client)
    s.media = [dict(type="original_mp4", source=s.original)]
    writer = Writer(s, repair=True)
    first = writer.prompt(4)
    writer.notes = ["5 绿灯亮起"]
    resumed = writer.prompt(3)
    assert "5 绿灯亮起" in resumed
    for text in (first, resumed):
        # Check the complete instruction, including polarity, on initial and resumed turns.
        assert "。沿用原片讲述和展示的顺序，包括倒叙、交替叙事。" in text
        assert "每项单独绑定" in text
        assert "优先保留原顺序和分组" in text and "原编号、名称和适用版本" in text
        assert "交代全片范围" in text and "具体发现和意义" not in text
        assert "概览帧没拍清" in text and "单人自述保持第一人称视角" in text
        assert "候选配图另记全片整数秒" in text and "与字幕和解说分开" in text
        assert "图注只写该帧可见" in text and "仍无把握就舍图" in text
        assert "data-source-units" in text
        assert ("video_read" in text) == hosted and ("movie.watch" in text) != hosted
        assert "各级标题以短语或陈述句为主" in text
        assert "连读标题、导语和段首" in text and "省去问号" in text
        assert "回看完整题头" in text and "别跨项合并" in text
        assert "标在正文上" in text and "配图数量由内容决定" in text
        assert "清晰原帧" in text
        assert "still-pair" in text and '用 "visual"' in text and 'class="route"' in text
        assert "不代人自称" in text and "不把相邻发言拼成承诺或因果" in text
        assert "口述和画面有冲突" in text
        assert "strong 加粗" in text and "画黄线" in text and "不嵌套" in text
        assert ("每批原声合计最多 240 秒" in text) == client
        for old in ("合并散落", "分散的解释", "按读者的问题", "连贯特稿", "接回对应问题"):
            assert old not in text

    s.brief = True
    s.original.stills = False
    brief = Writer(s, repair=True).prompt(3)
    assert "本片速览" in brief and "沿用原片讲述" not in brief
    assert "候选配图" not in brief and "同秒画面笔记" not in brief
    assert "still-pair" not in brief and '用 "visual"' not in brief
    assert "画黄线" not in brief
    assert '"guides"' not in brief and "共用题干" not in brief
    transcript = Evidence.writing_rules(standard=True)
    assert "合并散落" in transcript and "画黄线" not in transcript


def test_review_player_is_opt_in_and_excluded_from_the_reading_copy(tmp_path, movie):
    from video_report_agent.next_report.standard import render_standard

    plain = session(tmp_path / "plain", [(DRAFT, [READ])])
    plain.run(None, video=movie.path, original=True)
    assert not (plain.output / "review.html").exists()
    s = session(tmp_path / "review", [(DRAFT, [READ])])
    article = s.run(None, video=movie.path, original=True, review_player=True)
    assert len(s.calls) == 1
    assert (plain.output / "report.html").read_text() == (s.output / "report.html").read_text()
    review = (s.output / "review.html").read_text()
    assert 'id="review-video"' in review and "media-src blob:" in review
    assert "connect-src 'none'" in review and 'id="local-movie"' in review
    assert movie.path.name not in review and str(tmp_path) not in review
    assert "test movie bytes" not in review and "data:video" not in review
    assert "review-video" not in render_standard(article, public=True, origin="音画直读")
    assert json.loads((s.output / "receipt.json").read_text())["review_player"]


def test_review_player_rejects_other_inputs_before_generation(tmp_path):
    with pytest.raises(ValueError, match="本地核对页"):
        session(tmp_path, []).run(None, review_player=True)


def test_review_player_reveals_an_offscreen_table_cell(tmp_path, movie):
    from playwright.sync_api import sync_playwright

    cells = "".join(f"<td>比较项目 {i}</td>" for i in range(8))
    draft = (
        DRAFT
        + "<h2>核对数据</h2><table><tbody><tr>"
        + cells
        + '<td data-source-units="8">最后一项</td></tr></tbody></table>'
    )
    s = session(tmp_path, [(draft, [READ])])
    s.run(None, video=movie.path, original=True, review_player=True)
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 390, "height": 844}, offline=True)
        page.goto((s.output / "review.html").as_uri())
        visible = """() => {
          const r = document.querySelector("td:last-child").getBoundingClientRect();
          const box = document.querySelector(".scroll").getBoundingClientRect();
          return r.left >= box.left - 1 && r.right <= box.right + 1;
        }"""
        assert not page.evaluate(visible)
        page.locator("#review-next").click()
        page.wait_for_function(visible, timeout=1800)
        assert page.locator("#review-times button").inner_text() == "00:08"
        assert page.evaluate("window.scrollX === 0")
        page.close()


def test_review_player_seeks_local_video_and_rejects_wrong_file(tmp_path, movie):
    from playwright.sync_api import sync_playwright

    if not shutil.which("ffmpeg"):
        pytest.skip("requires FFmpeg")
    codecs = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"])
    if b"libx264 " not in codecs:
        pytest.skip("requires a browser-playable test clip")
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=300:sample_rate=24000",
            "-t",
            "20",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            movie.path,
        ],
        check=True,
    )
    draft = DRAFT + '<h2>转弯</h2><p data-source-units="7 9">注意来车。</p>'
    s = session(tmp_path, [(draft, [READ])])
    s.run(None, video=movie.path, original=True, review_player=True)
    errors, remote = [], []
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        for w in (1440, 390):
            page = browser.new_page(viewport={"width": w, "height": 850}, offline=True)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on(
                "request",
                lambda req: (
                    remote.append(req.url) if req.url.startswith(("http:", "https:")) else None
                ),
            )
            page.set_default_timeout(6000)
            page.goto((s.output / "review.html").as_uri())
            video = page.locator("#review-video")
            picker = page.locator("#local-movie")
            assert video.is_hidden() and not video.get_attribute("src")
            assert page.locator("#review-count").inner_text() == "1 / 2"
            with page.expect_file_chooser() as event:
                page.locator("#pick-movie").click()
            event.value.set_files(movie.path)
            page.wait_for_function(
                "()=>{const v=document.querySelector('video');"
                "return !v.seeking && v.paused && v.currentTime===5}"
            )
            assert video.get_attribute("src").startswith("blob:")
            page.locator("#review-next").click()
            assert page.locator("#review-count").inner_text() == "2 / 2"
            page.locator('[data-second="9"]').click()
            page.wait_for_function("document.querySelector('video').currentTime===9")
            page.locator("#rewind").click()
            assert video.evaluate("e=>e.currentTime===4 && e.paused")
            page.locator("main .lead").press("Enter")
            assert video.evaluate("e=>e.currentTime===5")
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth+1")
            picker.set_input_files({"name": "other.mp4", "mimeType": "video/mp4", "buffer": b"x"})
            assert video.is_hidden() and not video.get_attribute("src")
            assert "大小不符" in page.locator("#movie-status").inner_text()
            picker.set_input_files(movie.path)
            video.wait_for(state="visible")
            # A supported audio track may be the only stream a browser decodes.
            video.evaluate("""v => {
                Object.defineProperty(v, 'videoWidth', {value: 0});
                v.dispatchEvent(new Event('resize'));
            }""")
            page.locator("#review-next").click()
            assert "只能回听" in page.locator("#movie-status").inner_text()
            assert video.evaluate("v=>v.currentTime===7")
            page.locator("#review").evaluate("e=>e.dataset.duration='110'")
            picker.set_input_files(movie.path)
            page.get_by_text("视频时长不符", exact=False).wait_for()
            assert video.is_hidden() and not video.get_attribute("src")
            page.close()
    assert not errors and not remote


def test_original_review_and_reopen(tmp_path, movie):
    s = session(
        tmp_path,
        [
            ('{"action":"review"}\n' + DRAFT, [READ]),
            ('{"action":"reopen"}', None),
            (
                '{"action":"edit","start":2,"end":2,"submit":true}\n'
                '<p data-source-units="11">第二次亮起。</p>',
                [dict(READ, start=9, end=14, frames=[11.1], audio=[[9, 14]])],
            ),
        ],
    )
    s.run(None, video=movie.path, original=True)
    receipt = json.loads((s.output / "receipt.json").read_text())
    assert receipt["playback"]["audio_intervals"] == [[5, 14]]
    assert receipt["playback"]["replay_seconds"] == 1
    assert "第二次" in (s.output / "report.html").read_text()
    assert [r["name"] for r in s.stages] == ["review", "reopen", "edit"]


@pytest.mark.parametrize(
    "reads", [[], [dict(READ, audio=[])], [dict(READ, frames=[])], [dict(status="unverified")]]
)
def test_missing_real_modalities_never_publishes(tmp_path, movie, reads):
    s = session(tmp_path, [(DRAFT, reads)])
    s.max_calls = 1
    with pytest.raises(ValueError, match="原声和画面"):
        s.run(None, video=movie.path, original=True)
    assert s.calls[0]["usage"] == USAGE
    assert json.loads((s.output / "receipt.json").read_text())["status"] == "failed"
    assert not (s.output / "report.html").exists()


@pytest.mark.parametrize(
    "change",
    [
        {"strategy": "workflow"},
        {"model": "gpt-6.2-sol"},
        {"provider": config.GEMINI},
        {"native": False},
        {"terms": True},
        {"verify": True},
    ],
)
def test_unsupported_routes_are_rejected_before_model_use(tmp_path, movie, change):
    s = session(tmp_path, [])
    for k, v in change.items():
        setattr(s, k, v)
    with pytest.raises(ValueError):
        s.run(None, video=movie.path, original=True)
    assert s.calls == []


@pytest.mark.parametrize(
    "options",
    [
        {"sample_seconds": 1},
        {"seconds_per_frame": 80},
        {"attribution": "a\nb"},
        {"images": ["bad.jpg"]},
    ],
)
def test_does_not_mix_media_modes(tmp_path, movie, options):
    s = session(tmp_path, [])
    with pytest.raises(ValueError):
        s.run(None, video=movie.path, original=True, **options)
    assert not s.calls


@pytest.mark.parametrize(
    "args",
    [
        {"at": [5, 20]},
        {"audio": False},
        {"start": 10, "end": 10},
        {"start": -1},
        {"speed": float("nan")},
        {"speed": 4},
        {"width": 1},
        {"path": "other.mp4"},
        {"start": False},
        {"every": 0.1},
        {"at": [10], "end": 9},
    ],
)
def test_watch_rejects_invalid_decisions(movie, args):
    with pytest.raises(ValueError):
        Player(movie).watch(args)


def test_real_mp4_stereo_to_tool_and_codex_receipt(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("requires FFmpeg")
    src = tmp_path / "silent-name.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:sample_rate=24000",
            "-ac",
            "2",
            "-t",
            "3",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            src,
        ],
        check=True,
    )
    m = Movie.open(src)
    assert 2.9 < m.duration < 3.1
    args = dict(start=0.1, end=2.6, every=1.0, speed=1.5, width=300)
    reqs = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "watch", "arguments": args}},
        {"id": 4, "method": "tools/call", "params": {"name": "watch", "arguments": args}},
        {
            "id": 5,
            "method": "tools/call",
            "params": {"name": "watch", "arguments": {"audio": False, "at": [1.2]}},
        },
        {"id": 6, "method": "tools/call", "params": {"name": "other"}},
    ]
    stream = io.StringIO()
    serve(m, map(json.dumps, reqs), stream)
    replies = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert replies[1]["result"]["tools"][0]["name"] == "watch"
    good = replies[2]["result"]
    assert replies[3]["result"]["isError"]
    assert "isError" not in replies[4]["result"] and "error" in replies[5]
    original = Original(m, False)
    event = dict(
        type="mcp_tool_call",
        server="movie",
        tool="watch",
        status="completed",
        arguments=args,
        result={"content": [{"type": "text", "text": json.dumps(good)}]},
    )
    lines = [
        dict(type="item.completed", item=event),
        dict(type="item.completed", item=dict(type="agent_message", text="ok")),
        dict(type="turn.completed", usage=USAGE),
    ]
    r = codex.parse(map(json.dumps, lines), ASTRA, [], original=original)
    assert r["verified_windows"] == 1 and r["video_reads"][0]["audio"] == [[0.1, 2.6]]
    assert r["video_reads"][0]["frames"] == pytest.approx([0.1, 1.1, 2.1])
    assert "image/jpeg" not in str(r)
    event["server"] = "other"
    assert (
        codex.parse(map(json.dumps, lines), ASTRA, [], original=original)["status"]
        == "failed"
    )


def test_malformed_source_and_missing_track(tmp_path, monkeypatch):
    p = tmp_path / "clip.mp4"
    p.write_bytes(b"bad")
    monkeypatch.setattr(
        subprocess, "check_output", lambda *a, **kw: b'{"streams":[{"codec_type":"video"}]}'
    )
    with pytest.raises(ValueError, match="原声"):
        Movie.open(p)
    with pytest.raises(ValueError):
        Movie.open(tmp_path)


def test_local_receipt_cannot_invent_material(movie):
    args = dict(start=5, end=10, at=[6.0])
    meta = dict(frames=[6.03], audio=[[5, 10]], speed=1, width=1600)
    parts = [dict(type="audio", data="X"), dict(type="image", data="Y")]
    assert local_read(args, meta, parts, movie)["frames"] == [6.03]
    for change in [dict(audio=[[5, 9]]), dict(audio=[[6, 10]]), dict(frames=[12]), dict(speed=2)]:
        with pytest.raises(ValueError):
            local_read(args, dict(meta, **change), parts, movie)
    with pytest.raises(ValueError):
        local_read(args, meta, parts[1:], movie)


def test_abbreviated_cli_output_requires_the_exact_issued_receipt(movie, monkeypatch):
    from video_report_agent.report_runtime import playback

    monkeypatch.setattr(playback, "sound", lambda *a: b"audio-data")
    monkeypatch.setattr(playback, "frame", lambda p, t, w: (t, b"frame-data"))
    args = {"start": 2, "end": 11, "at": [5.25]}
    request = json.dumps(dict(id=1, method="tools/call", params=dict(name="watch", arguments=args)))
    log, output = io.StringIO(), io.StringIO()
    serve(movie, [request], output, log)
    sent = json.loads(log.getvalue())
    assert not any(word in str(sent) for word in ("data:", ".mp4", "audio-data", "frame-data"))
    assert set(sent) == {"meta", "arguments", "kinds", "seconds"}
    content = json.loads(output.getvalue())["result"]["content"]
    for raw in (b"audio-data", b"frame-data"):
        marker = base64.b64encode(raw).decode()
        assert any(part.get("data") == marker for part in content)
        assert marker not in log.getvalue()
    meta = json.loads(content[0]["text"])
    receipts = {sent["meta"]["read_id"]: sent}
    summary = local_read(args, meta, [], movie, receipts)
    assert summary["frames"] == [5.25] and summary["audio"] == [[2, 11]]
    assert receipts == {}
    for change in (dict(kinds=[]), dict(arguments={}), dict(meta=dict(meta, speed=2))):
        with pytest.raises(ValueError):
            local_read(args, meta, [], movie, {1: dict(sent, **change)})


def test_player_distinguishes_broad_replay_and_requested_detail(movie, monkeypatch):
    from video_report_agent.report_runtime import playback

    monkeypatch.setattr(playback, "sound", lambda *a: b"audio")
    monkeypatch.setattr(playback, "frame", lambda p, t, w: (t, b"frame"))
    player = Player(movie)
    player.watch(dict(start=0, end=10))
    player.watch(dict(start=10, end=20))
    assert player.heard == [[0, 20]]
    with pytest.raises(ValueError, match="原声已返回"):
        player.watch(dict(start=0, end=18))
    player.watch(dict(at=[11, 14], audio=False))
    player.watch(dict(start=3, end=4, replay=True))
    assert len(player.seen) == 4


def test_one_turn_uses_the_same_writing_rules_without_offering_guides(tmp_path, movie):
    from video_report_agent.next_report.evidence import Evidence
    from video_report_agent.report_runtime.agent import Writer

    rules = Evidence.writing_rules(standard=True, original=True)
    for provider, client in [(config.CODEX, False), (config.RESPONSES, False),
                             (config.RESPONSES, True)]:
        s = Session(
            tmp_path, None, ASTRA, "low", native=True, provider=provider,
            client_video=client, strategy="agent", max_calls=1,
        )
        s.original = Original(movie, provider == config.RESPONSES, client=client)
        s.media = [dict(type="original_mp4", source=s.original)]
        prompt = Writer(s, repair=True).prompt(1)
        assert prompt.count(rules) == 1
        assert "清晰原帧" not in prompt and "still-side" not in prompt
        assert '"guides"' not in prompt and "共用题干" not in prompt
        assert '"action":"bookmark"' not in prompt


def test_guide_catalog_keeps_each_detail_out_of_the_first_prompt(tmp_path, movie):
    from video_report_agent.next_report.guidance import GUIDES, read_guides

    s = session(tmp_path, [(DRAFT, [READ])])
    s.run(None, video=movie.path, original=True)
    prompt = (s.output / "request-1.txt").read_text()
    assert len(s.calls) == 1 and "guides" not in s.stages[0]
    for key in GUIDES:
        detail = read_guides([key], {})
        assert key in prompt and detail.strip() and detail not in prompt


def test_original_reads_only_requested_guides_across_turns(tmp_path, movie):
    s = session(tmp_path, [
        ('{"action":"bookmark","guides":["逐项","推导"]}\n5 观察指示灯。', [READ]),
        ('{"action":"review"}\n' + DRAFT, [READ]),
        ('{"action":"submit"}', None),
    ])
    s.run(None, video=movie.path, original=True)
    first, resumed, last = [(s.output / f"request-{i}.txt").read_text() for i in (1, 2, 3)]
    assert '"guides"' in first and "逐项" in first
    assert "共用题干" not in first and "推导跳步" not in first
    for text in (resumed, last):
        assert "5 观察指示灯。" in text and "沿用原片讲述和展示的顺序" in text
        assert text.count("共用题干") == text.count("推导跳步") == 1
        assert "测试配置" not in text and '"guides"' not in text
    receipt = json.loads((s.output / "receipt.json").read_text())
    assert receipt["stages"][0]["guides"] == ["逐项", "推导"]
    assert len(s.calls) == 3 and "共用题干" not in (s.output / "report.html").read_text()


@pytest.mark.parametrize("bad", [["../writing"], ["逐项", "对照", "推导"], "逐项", [{}], None])
def test_invalid_guide_does_not_discard_valid_notes(tmp_path, movie, bad):
    action = json.dumps(dict(action="bookmark", guides=bad))
    s = session(tmp_path, [(action + "\n5 绿灯。", [READ]), (DRAFT, [READ])])
    s.max_calls = 2
    s.run(None, video=movie.path, original=True)
    prompt = (s.output / "request-2.txt").read_text()
    assert "5 绿灯。" in prompt and "共用题干" not in prompt and '"guides"' not in prompt
    assert "合并散落" not in prompt and s.stages[0]["guides_ignored"]
    assert "guides" not in s.stages[0]


def test_guide_repeated_on_a_later_bookmark_preserves_both_notes(tmp_path, movie):
    action = '{"action":"bookmark","guides":["逐项"]}\n'
    s = session(tmp_path, [
        (action + "5 绿灯。", [READ]),
        (action + "9 红灯。", [READ]),
        (DRAFT, [READ]),
    ])
    s.max_calls = 3
    s.run(None, video=movie.path, original=True)
    prompt = (s.output / "request-3.txt").read_text()
    assert "5 绿灯。" in prompt and "9 红灯。" in prompt
    assert prompt.count("共用题干") == 1


def test_original_review_can_select_without_an_extra_video_read(tmp_path, movie):
    s = session(tmp_path, [
        ('{"action":"review","guides":["对照"]}\n' + DRAFT, [READ]),
        ('{"action":"submit"}', None),
    ])
    s.max_calls = 2
    s.run(None, video=movie.path, original=True)
    assert "测试配置" not in (s.output / "request-1.txt").read_text()
    assert "测试配置" in (s.output / "request-2.txt").read_text()
    assert len(s.calls) == 2 and len(s.original.reads) == 1


def test_bookmark_keeps_notes_and_all_evidence_without_raw_replay(tmp_path, movie):
    s = session(
        tmp_path,
        [
            ('{"action": "bookmark"}\n第 5 秒，听见提示音，待核验灯色。', [dict(READ, frames=[])]),
            (DRAFT, [dict(READ, audio=[])]),
        ],
    )
    s.run(None, video=movie.path, original=True)
    req = (s.output / "request-2.txt").read_text()
    assert "第 5 秒，听见提示音" in req and "movie.watch" in req and "data:audio" not in req
    html = (s.output / "report.html").read_text()
    assert "提示音" not in html and "绿灯亮起" in html
    assert [a["name"] for a in s.stages] == ["bookmark", "submit"]


def test_bookmark_alone_never_satisfies_video_evidence(tmp_path, movie):
    s = session(
        tmp_path,
        [
            ('{"action":"bookmark"}\n片段已听', [dict(READ, frames=[])]),
            ('{"action":"submit"}\n' + DRAFT, [dict(READ, frames=[])]),
        ],
    )
    s.max_calls = 2
    with pytest.raises(ValueError, match="原声和画面"):
        s.run(None, video=movie.path, original=True)
    assert not (s.output / "report.html").exists()
    assert '"action":"bookmark"' not in (s.output / "request-2.txt").read_text()


def test_audio_capacity_tracks_playback_and_cannot_be_reset_by_seeking(movie, monkeypatch):
    from video_report_agent.report_runtime import playback

    monkeypatch.setattr(playback, "PLAYBACK_SECONDS", 5)
    monkeypatch.setattr(playback, "sound", lambda *a: b"audio")
    player = Player(movie)
    player.watch(dict(start=0, end=6, speed=2))
    assert player.remaining == 2
    with pytest.raises(ValueError, match="容量"):
        player.watch(dict(start=10, end=17, speed=2))
    assert player.heard == [[0, 6]]
    player.watch(dict(start=12, end=16, speed=2))
    assert player.remaining == 0


def test_multiple_reads_do_not_prove_a_long_context_charge():
    from video_report_agent.report_runtime.accounting import record_result

    record = {}
    usage = dict(input_tokens=300000, cached_input_tokens=200000, output_tokens=5000)
    record_result(
        record,
        config.CODEX,
        dict(
            model=ASTRA,
            subscription=True,
            usage=usage,
            media_reads=8,
        ),
    )
    bounds = record["api_equivalent_range"]
    assert record["pricing_status"] == "aggregate_context_unknown"
    assert float(bounds["short_usd"]) == pytest.approx(1.08)
    assert float(bounds["long_usd"]) == pytest.approx(2.06)
    assert "cost" not in record


def hosted_media():
    call = dict(
        type="video_read_call",
        execution="server",
        call_id="v1",
        file_id="file-video",
        status="completed",
        start_seconds=4,
        end_seconds=10,
        modalities=["frames", "audio"],
    )
    result = dict(
        type="video_read_call_output",
        execution="server",
        call_id="v1",
        status="completed",
        output=dict(audio=dict(start_seconds=5), frames=[dict(timestamp_seconds=5.1)]),
    )
    return call, result


def test_hosted_match_identity_and_returned_channels(movie):
    call, result = hosted_media()
    for items in [
        [call, call, result],
        [call, result, result],
        [dict(call, file_id="file-wrong"), result],
        [{k: v for k, v in call.items() if k != "file_id"}, result],
        [call, dict(result, file_id="file-wrong")],
        [call, dict(result, call_id="x")],
        [call, dict(result, execution="client")],
        [call, dict(result, output=dict(frames=[dict(timestamp_seconds=20)]))],
    ]:
        with pytest.raises(ValueError):
            hosted_reads(items, "file-video", movie)
    for items in [
        [call],
        [call, dict(result, output="not available")],
        [call, dict(result, status="incomplete")],
    ]:
        assert hosted_reads(items, "file-video", movie) == [
            dict(status="unverified", requested=["audio", "frames"],
                 start_seconds=4, end_seconds=10)
        ]
    o = Original(movie, True)
    o.reads.extend(hosted_reads([call, result], "file-video", movie))
    assert "unit-000004" not in o.evidence().units
    assert o.summary()["audio_seconds"] is None
    o.reads = hosted_reads(
        [call, dict(result, output=dict(frames=[dict(timestamp_seconds=6)]))], "file-video", movie
    )
    with pytest.raises(ValueError):
        o.evidence()


@pytest.mark.parametrize(
    "failure",
    [
        "none", "upload", "response", "usage", "read", "cleanup", "bytes", "bad-id",
        "heartbeat", "recover",
    ],
)
def test_mock_hosted_mp4_full_lifecycle(tmp_path, monkeypatch, movie, failure):
    requests = []

    async def send(client, request, **kw):
        path = request.url.path
        assert request.url.host == "api.openai.com" and not client.follow_redirects
        requests.append((request.method, path))
        if path == "/v1/files":
            body = await request.aread()
            assert movie.path.read_bytes() in body and b"user_data" in body
            assert b"source.mp4" in body and b"expires_after[seconds]" in body
            if failure == "upload":
                return httpx.Response(403, request=request)
            return httpx.Response(
                200,
                request=request,
                json={
                    "id": "file-../x" if failure == "bad-id" else "file-video",
                    "bytes": 1 if failure == "bytes" else movie.path.stat().st_size,
                },
            )
        if path == "/v1/files/file-video":
            assert request.method == "DELETE"
            return httpx.Response(
                503 if failure == "cleanup" else 200,
                request=request,
                json=dict(deleted=True, id="file-video"),
            )
        assert path == "/v1/responses"
        payload = json.loads(request.read())
        assert payload["store"] is False
        assert payload["tools"] == [{"type": "video_read", "execution": "server"}]
        assert payload["tool_choice"] == "required"
        assert payload["input"][0]["content"][-1] == dict(
            type="input_video_reference", execution="server", file_id="file-video"
        )
        assert "demo.mp4" not in str(payload) and "movie.watch" not in str(payload)
        if failure == "response":
            return httpx.Response(503, request=request)
        if failure == "heartbeat":
            import asyncio

            class Heartbeats(httpx.AsyncByteStream):
                async def __aiter__(self):
                    while True:
                        await asyncio.sleep(0.01)
                        yield b": heartbeat\n\n"

            return httpx.Response(200, request=request, stream=Heartbeats())
        call, result = hosted_media()
        draft = DRAFT
        if failure == "recover":
            turn = requests.count(("POST", "/v1/responses"))
            if turn < 3:
                result["output"]["frames"] = []
            else:
                del result["output"]["audio"]
            if turn > 1:
                prompt = payload["input"][0]["content"][0]["text"]
                assert "绿灯亮起" in prompt and "先用 video_read 补读画面" in prompt
                assert '"action":"reopen"' not in prompt
                draft = '{"action":"submit"}'
        if failure == "read":
            result["call_id"] = "invalid"
        output = [
            dict(
                type="message",
                phase="commentary",
                content=[dict(type="output_text", text="先读片。")],
            ),
            call,
            result,
            dict(
                type="message",
                phase="final_answer",
                content=[
                    dict(type="output_text", text=draft[:12]),
                    dict(type="output_text", text=draft[12:]),
                ],
            ),
        ]
        response = dict(
            model=ASTRA,
            status="completed",
            output=output,
            usage=None if failure == "usage" else USAGE,
        )
        return httpx.Response(
            200,
            request=request,
            text="data: " + json.dumps(dict(type="response.completed", response=response)) + "\n\n",
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    if failure == "heartbeat":
        monkeypatch.setattr(
            "video_report_agent.report_runtime.api.request_timeout",
            lambda limit, **kw: 0.3 if limit == 900 else limit,
        )
    chosen = config.selection(ASTRA, "low", provider=config.RESPONSES)
    s = build_session(tmp_path / "hosted", chosen, strategy="agent", native=True)
    if failure == "recover":
        s.hosted = True
        s.run(None, video=movie.path, original=True)
        assert len(s.calls) == 3 and s.max_calls == 6
        assert requests.count(("POST", "/v1/files")) == 1
        assert requests.count(("DELETE", "/v1/files/file-video")) == 1
        assert [r["status"] for r in s.stages] == ["rejected"] * 2 + ["submitted"]
        assert all(r["missing"] == "画面" for r in s.stages[:-1])
        assert "绿灯亮起" in (s.output / "report.html").read_text()
        assert not (s.output / "evidence-draft.txt").exists()
        assert not list(s.output.glob("answer-*.txt"))
    elif failure in ("none", "cleanup", "usage"):
        s.run(None, video=movie.path, original=True)
        assert (s.output / "answer-1.txt").read_text() == DRAFT and len(s.calls) == 1
        assert ("cost" in s.calls[0]) == (failure != "usage")
    else:
        with pytest.raises(
            (ValueError, httpx.HTTPError), match="总等待时间" if failure == "heartbeat" else None
        ):
            s.run(None, video=movie.path, original=True)
        assert not (s.output / "report.html").exists()
    receipt = (s.output / "receipt.json").read_text()
    assert "test-only" not in receipt
    if failure not in ("bad-id", "upload"):
        assert requests[-1] == ("DELETE", "/v1/files/file-video")
        assert "unconfirmed" in receipt if failure == "cleanup" else "deleted" in receipt
    else:
        assert len(requests) == 1
    if failure == "read":
        assert s.calls[0]["usage"] == USAGE
        assert s.calls[0]["failure_category"] == "video_protocol_error"


def test_cli_rejects_preset_sampling_before_reading(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Movie, "open", lambda *a, **kw: pytest.fail("should not read movie"))
    monkeypatch.setattr(config, "login", lambda: None)
    with pytest.raises(SystemExit):
        main(
            [
                "--mp4",
                str(tmp_path / "source.mp4"),
                "--provider",
                config.CODEX,
                "--model",
                "codex-"+ASTRA,
                "--sample-seconds",
                "12",
                "--output",
                str(tmp_path / "no"),
            ]
        )
    assert "agent 自主采样" in capsys.readouterr().err
    assert not (tmp_path / "no").exists()


def test_stills_are_opt_in_and_only_embed_decoded_frames(tmp_path, movie, monkeypatch):
    from video_report_agent.next_report.render import Article
    from video_report_agent.next_report.standard import render_standard
    from video_report_agent.report_runtime import original

    selected = []

    def decode(path, t, width):
        assert path == movie.path
        selected.append(t)
        return t + 0.0005, b"jpeg sample"

    monkeypatch.setattr(original, "frame", decode)
    shot = '<p class="still" data-source-units="5">时刻与<strong>信号灯</strong>。</p>'
    # 7 exists only in the soundtrack. Require the author to remove this caption.
    other = '<p class="still" data-source-units="7">另一个时刻。</p>'
    s = session(tmp_path, [(DRAFT + shot + other, [READ]), (DRAFT + shot, [])])
    article = s.run(None, video=movie.path, original=True, stills=True)
    assert selected == pytest.approx([5.0995])
    prompt = (s.output / "request-1.txt").read_text()
    assert "亲眼辨认" in prompt and "图注只写该帧可见" in prompt
    html = (s.output / "report.html").read_text()
    assert 'class="still-image"' in html and "00:05" in html
    assert "另一个时刻" not in html and html.count("data:image/jpeg;base64,") == 1
    assert s.stages[0]["missing_frames"] == [7]
    assert "图注缺少实际帧的全片秒数 [7]" in (s.output / "request-2.txt").read_text()
    exported = render_standard(article, public=True, origin="音画直读")
    assert "<script" not in exported and "data:image/jpeg" not in exported and "信号灯" in exported
    restored = Article(html, article.source, imported=True)
    assert "信号灯" in restored.html and "jpeg sample" not in restored.html
    assert "data:image/jpeg" not in restored.html
    assert restored.references == article.references


def test_disabled_stills_stays_text_even_with_model_request(tmp_path, movie, monkeypatch):
    from video_report_agent.report_runtime import original

    monkeypatch.setattr(original, "frame", lambda *a: pytest.fail("unexpected decoder"))
    shot = '<p class="still" data-source-units="5">原文成立。</p>'
    s = session(tmp_path, [(DRAFT + shot, [READ])])
    s.run(None, video=movie.path, original=True)
    prompt = (s.output / "request-1.txt").read_text()
    assert "清晰原帧" not in prompt and "still-side" not in prompt
    html = (s.output / "report.html").read_text()
    assert "原文成立" in html and "data:image/jpeg" not in html and "<dialog" not in html


def test_still_decode_failure_never_substitutes_a_different_frame(tmp_path, movie, monkeypatch):
    from video_report_agent.report_runtime import original

    monkeypatch.setattr(original, "frame", lambda *a: (5.5, b"wrong"))
    s = session(tmp_path, [(DRAFT + '<p class="still" data-source-units="5">绿灯。</p>', [READ])])
    s.run(None, video=movie.path, original=True, stills=True)
    assert "data:image/jpeg" not in (s.output / "report.html").read_text()
    assert s.original.illustrated == [dict(status="caption_only", pts=5.1)]


def test_original_gallery_keyboard_navigation_and_mobile_heading(tmp_path, movie, monkeypatch):
    from playwright.sync_api import sync_playwright

    from video_report_agent.report_runtime import original

    def jpeg(path, t, width):
        return t + 0.0005, subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=160x90",
                "-frames:v",
                "1",
                "-c:v",
                "mjpeg",
                "-f",
                "image2pipe",
                "pipe:1",
            ]
        )

    if not shutil.which("ffmpeg"):
        pytest.skip("requires FFmpeg")
    monkeypatch.setattr(original, "frame", jpeg)
    draft = (
        DRAFT.replace("试车", "路口的两次信号变化，如何通过观察判断先后顺序？")
        + '<h2>变化</h2><p class="still" data-source-units="5">一次。</p>'
        + '<p class="still" data-source-units="9">二次。</p>'
    )
    s = session(tmp_path, [(draft, [READ])])
    s.run(None, video=movie.path, original=True, stills=True, attribution=ORIGIN + "?p=2&t=4")
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        for w in (1350, 390):
            page = browser.new_page(viewport={"width": w, "height": 840}, offline=True)
            page.goto((s.output / "report.html").as_uri())
            assert page.evaluate("innerWidth >= document.documentElement.scrollWidth")
            if w == 390:
                assert page.evaluate("""()=>{
                  const h=document.querySelector('h1'), r=document.createRange();
                  r.selectNodeContents(h);
                  const t=document.querySelector('.report-theme-toggle').getBoundingClientRect();
                  return [...r.getClientRects()].every(b=>b.right<=t.left||b.top>=t.bottom)
                }""")
            gallery = page.locator(".still-image")
            assert gallery.count() == 2
            gallery.first.focus()
            page.keyboard.press("Enter")
            assert page.locator(".still-viewer").is_visible()
            from urllib.parse import parse_qs, urlsplit

            link = page.locator(".still-time a").first
            url = urlsplit(link.get_attribute("href"))
            assert url.hostname == "player.bilibili.com"
            assert parse_qs(url.query) == {
                "bvid": ["BV1qxn16yEvP"], "t": ["5"], "autoplay": ["0"],
                "poster": ["0"], "danmaku": ["0"], "p": ["2"],
            }
            assert page.locator(".still-viewer p").inner_text() == "00:05 一次。"
            photo = page.locator(".still-viewport img")
            photo.focus()
            page.keyboard.press("Enter")
            assert photo.get_attribute("aria-pressed") == "true"
            assert page.locator(".still-viewport img.zoom").count() == 1
            page.keyboard.press("ArrowRight")
            assert photo.get_attribute("aria-pressed") == "false"
            assert page.locator(".still-viewer p").inner_text() == "00:09 二次。"
            assert "t=9&" in page.locator(".still-viewer .still-time a").get_attribute("href")
            page.locator(".still-viewport img").click()
            assert page.locator(".still-viewport img.zoom").count() == 1
            page.keyboard.press("Escape")
            assert not page.locator(".still-viewer").is_visible()
            page.close()


def test_distributed_reads_merge_overlaps_but_leave_unseen_gaps_unavailable(movie, monkeypatch):
    from video_report_agent.report_runtime import playback

    monkeypatch.setattr(playback, "frame", lambda p, t, w: (t, b"picture"))
    monkeypatch.setattr(playback, "sound", lambda *a: b"sound")
    player = Player(movie)
    args = dict(at=[2, 3, 11, 18], excerpt=3, speed=2, width=300)
    output = player.watch(args)
    meta = json.loads(output["content"][0]["text"])
    assert meta["audio"] == [[2, 6], [11, 14], [18, 20]]
    assert player.remaining == pytest.approx(playback.PLAYBACK_SECONDS - 4.5)
    o = Original(movie, False)
    o.reads.append(local_read(args, meta, output["content"], movie))
    assert o.summary()["audio_seconds"] == 9
    assert "unit-000009" not in o.evidence().units
    assert "unit-000012" in o.evidence().units
    assert "[2.0, 6.0]" in o.instructions(False)
    assert "[0, 20]" not in o.instructions(False)
    with pytest.raises(ValueError):
        local_read(args, dict(meta, audio=[[2, 6], [6, 14], [18, 20]]), output["content"], movie)
    with pytest.raises(ValueError):
        player.watch(dict(excerpt=7))
    with pytest.raises(ValueError):
        player.watch(dict(audio=False, excerpt=7, every=10))


def test_variable_duration_batch_uses_only_requested_audio(movie, monkeypatch):
    from video_report_agent.report_runtime import playback

    extracted = []

    def capture(path, start, length, speed):
        extracted.append((start, length))
        return b"ok"

    monkeypatch.setattr(playback, "sound", capture)
    player = Player(movie)
    args = dict(ranges=[[12, 13], [5, 9], [1, 7]], speed=2)
    parts = player.watch(args)["content"]
    assert extracted == [(1, 8), (12, 1)]
    assert local_read(args, json.loads(parts[0]["text"]), parts, movie)["audio"] == [
        [1, 9],
        [12, 13],
    ]
    for bad in ([[1]], [[12, 13, 14]], [[10, 9]], [[5, 25]], [[True, 3]]):
        with pytest.raises(ValueError):
            player.watch(dict(ranges=bad))
    with pytest.raises(ValueError):
        player.watch(dict(ranges=[[0, 1]], excerpt=1, every=1))


def test_per_result_transport_bound_preserves_capacity_for_split_reads(movie, monkeypatch):
    from video_report_agent.report_runtime import playback

    monkeypatch.setattr(playback, "sound", lambda *a: b"sound")
    player = Player(Movie(movie.path, 2400, movie.width, movie.height))
    with pytest.raises(ValueError, match="单次原声"):
        player.watch(dict(speed=2))
    assert player.heard == [] and player.remaining == playback.PLAYBACK_SECONDS
    player.watch(dict(end=1200, speed=2))
    player.watch(dict(start=1200, speed=2))
    assert player.heard == [[0, 2400]] and player.remaining == playback.PLAYBACK_SECONDS - 1200


def test_ambiguous_same_second_never_embeds_the_wrong_frame(tmp_path, movie, monkeypatch):
    from video_report_agent.report_runtime import original

    monkeypatch.setattr(original, "frame", lambda *a: pytest.fail("ambiguous frame"))
    s = session(
        tmp_path,
        [
            (
                DRAFT + '<p class="still" data-source-units="5">后一张图。</p>',
                [dict(READ, frames=[5.1, 5.8])],
            )
        ],
    )
    s.run(None, video=movie.path, original=True, stills=True)
    assert s.original.illustrated == [dict(status="caption_only")]
    assert "data:image/jpeg" not in (s.output / "report.html").read_text()


@pytest.mark.parametrize(
    ("full", "crop", "embed"),
    [([], 5.8, False), ([5.1], 5.8, False), ([5.1], 5.1, True)],
)
def test_cropped_frame_never_selects_a_different_full_frame(
    tmp_path, movie, monkeypatch, full, crop, embed
):
    from video_report_agent.report_runtime import original

    def decode(path, t, width):
        assert embed and t == pytest.approx(5.0995)
        return 5.1, b"frame"

    monkeypatch.setattr(original, "frame", decode)
    draft = DRAFT + '<p class="still" data-source-units="5">灯光变化。</p>'
    call, result = hosted_media()
    call["frames"] = {"crop": {"x": 10, "y": 10, "width": 80, "height": 60}}
    result["output"]["frames"] = [{"timestamp_seconds": crop}]
    reads = [dict(READ, frames=full), *hosted_reads([call, result], "file-video", movie)]
    s = session(tmp_path, [(draft, reads)])
    s.run(None, video=movie.path, original=True, stills=True)
    html = (s.output / "report.html").read_text()
    assert ("data:image/jpeg" in html) == embed and "灯光变化。" in html


def test_review_original_keeps_density_feedback_and_skips_transcript_lookup(tmp_path, movie):
    draft = DRAFT + '<p>第二段。</p><p>第三段。</p><p class="callout">' + "说明" * 65 + "</p>"
    s = session(
        tmp_path, [('{"action":"review"}\n' + draft, [READ]), ('{"action":"submit"}', None)]
    )
    s.run(None, video=movie.path, original=True)
    prompt = (s.output / "request-2.txt").read_text()
    assert "起有连续正文" in prompt and "可能过密" in prompt
    assert "回看收尾" not in prompt and "以下连续片段" not in prompt


def test_watch_refuses_an_already_heard_range_hidden_in_a_new_batch(movie, monkeypatch):
    from video_report_agent.report_runtime import playback

    monkeypatch.setattr(playback, "sound", lambda *a: b"sound")
    p = Player(movie)
    p.watch(dict(start=0, end=10))
    before = p.remaining
    with pytest.raises(ValueError, match="原声已返回"):
        p.watch(dict(ranges=[[0, 10], [16, 18]]))
    assert p.remaining == before
    p.watch(dict(ranges=[[2, 3], [16, 18]], replay=True))
    assert p.remaining == before - 3


def test_cli_ctrl_c_saves_real_completed_reads_then_propagates(tmp_path, movie, monkeypatch):
    from pathlib import Path

    def interrupt(command, **kw):
        args = json.loads(
            next(a.split("=", 1)[1] for a in command if a.startswith("mcp_servers.movie.args="))
        )
        log = Path(args[-1])
        m = dict(audio=[[0, 5]], frames=[1], speed=1, width=1600, read_id=1)
        opts = dict(start=0, end=5, at=[1])
        log.write_text(
            json.dumps(dict(meta=m, arguments=opts, kinds=["audio", "image"], seconds=0.2)) + "\n"
        )
        item = dict(
            type="mcp_tool_call",
            server="movie",
            tool="watch",
            status="completed",
            arguments=opts,
            result=dict(content=[dict(type="text", text=json.dumps(m))]),
        )
        kw["stdout"].write((json.dumps(dict(type="item.completed", item=item)) + "\n").encode())
        raise KeyboardInterrupt

    monkeypatch.setattr(codex, "login", lambda: "codex")
    monkeypatch.setattr(codex.subprocess, "run", interrupt)
    s = Session(
        tmp_path / "stop",
        codex.codex,
        ASTRA,
        "low",
        native=True,
        strategy="agent",
        provider=config.CODEX,
    )
    with pytest.raises(KeyboardInterrupt):
        s.run(None, video=movie.path, original=True)
    r = json.loads((s.output / "receipt.json").read_text())
    assert r["status"] == "failed" and r["calls"][0]["failure"] == "cli_cancelled"
    assert r["playback"]["audio_seconds"] == 5
    assert not (s.output / "report.html").exists()


def test_original_brief_uses_audio_and_picture_without_stills(tmp_path, movie):
    s = session(tmp_path, [(DRAFT, [READ])])
    s.brief = True
    result = s.run(None, video=movie.path, original=True)
    assert not result.standard and not s.check_layout
    assert "速览" in (s.output / "request-1.txt").read_text()
    assert "绿灯亮起" in (s.output / "report.html").read_text()


def original_download(source, run):
    path = run / "download/source.mp4"
    path.parent.mkdir()
    path.write_bytes(b"fixture")
    return SimpleNamespace(media_path=path, title="试车", uploader="甲", attribution=ORIGIN)


@pytest.mark.parametrize("mode", ["standard", "brief"])
@pytest.mark.parametrize("hosted", [True, False])
@pytest.mark.parametrize("preview", [False, True])
def test_original_url_does_not_transcribe(tmp_path, movie, mode, monkeypatch, hosted, preview):
    from video_report_agent import pipeline
    from video_report_agent.report_runtime import providers
    from video_report_agent.storage import Store

    monkeypatch.setattr(config, "login", lambda: "test")
    from video_report_agent.report_runtime import original

    monkeypatch.setattr(original, "frame", lambda path, t, width: (t + 0.0005, b"synthetic"))
    draft = DRAFT
    if mode == "standard":
        draft += '<p class="still" data-source-units="5">画面。</p>'
    monkeypatch.setattr(providers, "codex", session(tmp_path, [(draft, [READ])]).backend)
    monkeypatch.setattr(pipeline, "prepare_source", lambda *a, **kw: pytest.fail("subtitle"))

    branches = []

    def download(source, run):
        branches.append("full")
        return original_download(source, run)

    def preview_download(source, run, metadata, prepared, *, original):
        branches.append("preview")
        assert original and metadata["title"] == "试车" and metadata["uploader"] == "甲"
        return original_download(source, run)

    material = dict(version=1, video_id="bilibili-BV1qxn16yEvP-p1", snapshot=dict(
        preview=dict(duration_ms=20000, full_duration_ms=100000),
        duration_ms=20000, title="试车", uploader="甲", attribution=ORIGIN,
    ))
    monkeypatch.setattr(pipeline, "prepare_source_result", lambda *a, **kw: {"material": material})
    monkeypatch.setattr(pipeline, "download_preview", preview_download)
    monkeypatch.setattr(pipeline, "download_original_video", download)
    run = pipeline.create_run(
        tmp_path,
        "BV1qxn16yEvP",
        prepared_source=material if preview and hosted else None,
        source_access=preview,
        runtime_name="next",
        original_video=True,
        hosted=hosted,
        original_consent="playback" if hosted else None,
        report_mode=mode,
        transcript_mode="auto",
        model_selection=dict(provider=config.CODEX, model=ASTRA, thinking="low"),
    )
    status = pipeline.generate(run, render_image=False)
    assert status["state"] == "RENDERED", status
    assert branches == ["preview" if preview else "full"]
    assert not (run / "transcript.md").exists()
    assert not (run / "download/source.mp4").exists()
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    html = store.html(run.name)
    assert "绿灯亮起" in html
    assert ("仅包含试看部分" in html) == preview
    assert 'class="masthead"' in html and f'data-mode="{mode}"' in html
    assert "<nav" not in html and "report-nav" not in html
    assert html.count('href="https://vreport.tri4t.xyz"') == 1
    assert ("data:image/jpeg" in html) == (mode == "standard")
    assert ("player.bilibili.com" in html) == (mode == "standard")
    if hosted:
        assert "<script" not in html
        assert bool(store.run(run.name)["input"]["next_runtime"].get("stills")) == (
            mode == "standard"
        )
    assert not status["asr_performed"]


def test_failed_original_keeps_only_internal_draft_and_specific_error(tmp_path, movie, monkeypatch):
    from video_report_agent import pipeline
    from video_report_agent.report_runtime import providers
    from video_report_agent.storage import Store

    monkeypatch.delenv("VREPORT_MAX_CALLS", raising=False)
    assert config.max_calls() == 6
    monkeypatch.setenv("VREPORT_MAX_CALLS", "2")
    monkeypatch.setattr(config, "login", lambda: "test")
    reads = [dict(READ, frames=[])]
    writer = session(tmp_path, [
        (DRAFT, reads),
        ('{"action":"revise","submit":true}\n@@ 1-1\n<h1>改稿</h1>', reads),
    ])
    monkeypatch.setattr(providers, "codex", writer.backend)

    monkeypatch.setattr(pipeline, "download_original_video", original_download)
    run = pipeline.create_run(
        tmp_path, "BV1qxn16yEvP", runtime_name="next", original_video=True,
        hosted=True, original_consent="playback", transcript_mode="auto",
        model_selection=dict(provider=config.CODEX, model=ASTRA, thinking="low"),
    )
    status = pipeline.generate(run, render_image=False)
    assert status["error_code"] == "ORIGINAL_EVIDENCE_INCOMPLETE", status
    assert status["error_category"] == "REPORT_INVALID" and "缺少画面" in status["error"]
    store = Store(tmp_path / "state.sqlite3", initialize=False)
    docs = store.documents(run.name)
    assert docs["next/evidence-draft.txt"] == DRAFT.replace("试车", "改稿")
    receipt = json.loads(docs["next/receipt.json"])
    assert receipt["status"] == "failed" and len(receipt["calls"]) == 2
    assert [row["status"] for row in receipt["stages"]] == ["rejected", "failed"]
    assert all("缺少画面" in row["reason"] for row in receipt["stages"])
    assert not (run / "report.html").exists() and not (run / "download/source.mp4").exists()
    trace = (run / "run.trace.jsonl").read_text()
    assert "缺少画面" in trace and "绿灯亮起" not in trace


def test_download_limits_original_before_read(tmp_path, monkeypatch):
    from video_report_agent import ingest

    def reject(command, run, runner):
        assert command[command.index("--match-filter") + 1] == "duration <= 6000"
        assert command[command.index("--remux-video") + 1] == "mp4"
        assert "bestaudio" not in command
        return SimpleNamespace(returncode=101)

    monkeypatch.setattr(ingest, "_run_download", reject)
    src = ingest.validate_bilibili_url("BV1qxn16yEvP")
    with pytest.raises(ingest.UrlIngestError, match="100") as exc:
        ingest.download_original_video(src, tmp_path)
    assert exc.value.category == "ORIGINAL_VIDEO_INVALID"


def test_original_rejects_public_and_transcript_settings(tmp_path, monkeypatch):
    from video_report_agent import pipeline

    monkeypatch.setattr(config, "login", lambda: "test")
    params = dict(
        runtime_name="next",
        original_video=True,
        transcript_mode="auto",
        model_selection=dict(provider=config.CODEX, model=ASTRA, thinking="low"),
    )
    for option in [
        dict(hosted=True),
        dict(term_correction=True),
        dict(visual_enhancement=True),
        dict(transcript_sources=["asr"]),
        dict(runtime_name="pi"),
    ]:
        with pytest.raises(ValueError, match="原片"):
            pipeline.create_run(tmp_path, "BV1qxn16yEvP", **(params | option))


def test_long_video_needs_separated_frames_and_allows_progress(tmp_path, movie, monkeypatch):
    long = Movie(movie.path, 2365, 640, 360)
    monkeypatch.setattr(Movie, "open", lambda _: long)
    sound = dict(READ, end=2365, audio=[[5, 2365]], frames=[])
    submit = '{"action":"submit"}'
    replies = [(DRAFT, [sound])]
    for t in (5, 5.5, 900, 900, 2250):
        replies.append((submit, [dict(READ, start=0, end=2365, frames=[t], audio=[])]))
    s = session(tmp_path, replies)
    s.max_calls = 6
    s.run(None, video=movie.path, original=True)
    assert [r.get("stalled") for r in s.stages] == [0, 0, 1, 0, 1, None]
    assert len(s.calls) == 6 and (s.output / "report.html").exists()
    assert not list(s.output.glob("evidence-*.txt"))


@pytest.mark.parametrize("last", ["invalid", '{"action":"reopen"}', '{"action":"submit"}'])
def test_stalled_recovery_stops_and_preserves_full_draft(tmp_path, movie, last):
    from video_report_agent.failures import MissingOriginalEvidence

    sound = [dict(READ, frames=[])]
    partial = "<h1>半份</h1>"
    s = session(tmp_path, [(DRAFT, sound), (partial, sound), (last, [])])
    s.hosted = True
    s.max_calls = 6
    s.trace_root = tmp_path
    with pytest.raises(MissingOriginalEvidence, match="画面"):
        s.run(None, video=movie.path, original=True)
    assert len(s.calls) == 3
    assert s.stages[-1]["missing"] == "画面" and s.stages[-1]["stalled"] == 2
    assert (s.output / "evidence-first.txt").read_text() == DRAFT
    assert (s.output / "evidence-draft.txt").read_text() == DRAFT
    assert (s.output / "evidence-revision.txt").read_text() == (
        DRAFT if last.endswith('submit"}') else partial
    )
    event = json.loads((tmp_path / "model-attempts.jsonl").read_text().splitlines()[-1])
    assert event["failure_category"] == "original_evidence_incomplete"
    assert not (s.output / "report.html").exists()


def test_still_must_match_an_observed_second(tmp_path, movie):
    from video_report_agent.failures import MissingOriginalEvidence

    draft = DRAFT + '<p class="still" data-source-units="7">信号灯变蓝。</p>'
    s = session(tmp_path, [(draft, [READ]), ('{"action":"submit"}', [READ])])
    s.max_calls = 2
    with pytest.raises(MissingOriginalEvidence):
        s.run(None, video=movie.path, original=True, stills=True)
    assert s.stages[-1]["missing_frames"] == [7]
    assert not (s.output / "report.html").exists()

    extra = dict(READ, frames=[7.1], audio=[])
    s = session(tmp_path / "fixed", [(draft, [READ]), ('{"action":"submit"}', [extra])])
    s.run(None, video=movie.path, original=True)
    assert (s.output / "report.html").is_file()


def test_hosted_requests_distinguish_missing_and_unrequested_frames(movie):
    call, result = hosted_media()
    result["output"]["frames"] = None
    call["frames"] = dict(fps=0.5, size=dict(width=320, height=180), url="private")
    both, = hosted_reads([call, result], "file-video", movie)
    assert both["requested"] == ["audio", "frames"] and both["frames"] == []
    assert (both["fps"], both["width"], both["height"]) == (0.5, 320, 180)
    assert "private" not in str(both) and "file-video" not in str(both)
    call.update(modalities=["audio"], frames=None)
    audio, = hosted_reads([call, result], "file-video", movie)
    assert audio["requested"] == ["audio"] and "fps" not in audio


def test_original_deadline_stops_before_paid_retry(tmp_path, movie, monkeypatch):
    from video_report_agent.failures import RequestDeadline
    from video_report_agent.report_runtime import attempts

    s = session(tmp_path, [(DRAFT, [dict(READ, frames=[])])])
    s.trace_root = tmp_path
    monkeypatch.setattr(attempts, "time_left", lambda: 119 if s.calls else 300)
    assert attempts.request_timeout(900, original=True) == 255
    with pytest.raises(RequestDeadline):
        s.run(None, video=movie.path, original=True)
    assert len(s.calls) == 1 and (s.output / "evidence-draft.txt").read_text() == DRAFT
    event = json.loads((tmp_path / "model-attempts.jsonl").read_text().splitlines()[-1])
    assert event["failure_category"] == "execution_timeout"


def test_codex_dispatch_never_counts_as_a_movie_read(movie):
    original = Original(movie, False)
    wrapper = dict(type="tool_call", id="dispatch", tool="exec")
    actual = dict(
        type="mcp_tool_call", server="movie", tool="watch", status="completed",
        arguments=dict(start=5, end=10, at=[6]),
        result=dict(content=[
            dict(type="text", text=json.dumps(dict(
                frames=[6.1], audio=[[5, 10]], speed=1, width=1600,
            ))),
            dict(type="audio", data="fixture"),
            dict(type="image", data="fixture"),
        ]),
    )

    def parse(*items):
        events = [dict(type="item.completed", item=i) for i in items]
        events.extend([
            dict(type="item.completed", item=dict(type="agent_message", text="ok")),
            dict(type="turn.completed", usage=USAGE),
        ])
        return codex.parse(map(json.dumps, events), ASTRA, [], original=original)

    assert parse(wrapper)["status"] == "failed"
    assert parse(wrapper, actual)["verified_windows"] == 1
    assert parse(wrapper, actual)["status"] == "completed"
    for forbidden in [dict(wrapper, command="x"), dict(wrapper, tool="other"),
                      dict(type="command_execution")]:
        assert parse(forbidden, actual)["status"] == "failed"


def test_tools_only_turn_is_not_an_implicit_submission(tmp_path, movie):
    s = session(tmp_path, [
        (DRAFT, [dict(READ, frames=[])]),
        ("", [dict(READ, audio=[])]),
        ('{"action":"submit"}', []),
    ])
    s.run(None, video=movie.path, original=True)
    assert s.calls[1]["empty_action"]
    assert [r["status"] for r in s.stages] == ["rejected", "rejected", "submitted"]


def test_original_layout_outage_keeps_delivery_and_cleans_recovery(tmp_path, movie):
    from video_report_agent.report_runtime.container import recover_stage

    draft = DRAFT + "<h2>试验</h2>" + f'<p data-source-units="5">{"变化" * 95}</p>' * 3
    s = session(tmp_path, [
        (draft, [dict(READ, frames=[])]),
        ('{"action":"submit"}', [dict(READ, audio=[])]),
    ])
    s.hosted = True
    s.output = tmp_path / ".next-job/next"
    generate = s.backend

    def outage(*args):
        if len(s.calls) == 3:
            assert (s.output / "draft.txt").is_file()
            raise httpx.ReadTimeout("fixture")
        return generate(*args)

    s.backend = outage
    s.run(None, video=movie.path, original=True)
    assert s.stages[-1]["status"] == "kept_submission"
    assert (s.output / "report.html").is_file()
    recover_stage(tmp_path)
    assert (tmp_path / "next/draft.txt").is_file()
    assert not list((tmp_path / "next").glob("evidence-*.txt"))


@pytest.mark.parametrize("partial", ["<h1>半稿</h1>", DRAFT])
@pytest.mark.parametrize("recovered", [True, False])
def test_recovery_never_promotes_a_truncated_replacement(tmp_path, movie, partial, recovered):
    full = DRAFT + '\n<p data-source-units="8">保留最后一步。</p>'
    sound = [dict(READ, frames=[])]
    s = session(tmp_path, [
        (full, sound),
        (partial, [READ] if recovered else sound),
        ('{"action":"submit"}', None if recovered else [READ]),
    ])
    s.run(None, video=movie.path, original=True)
    assert "保留最后一步" in (s.output / "draft.txt").read_text()
    assert "保留最后一步" in (s.output / "request-3.txt").read_text()


@pytest.mark.parametrize("second", [7, 14])
def test_missing_caption_recovery_prefers_new_submission_to_saved_draft(tmp_path, movie, second):
    newer = DRAFT.replace("绿灯", "红灯")
    newer += f'\n<p class="still" data-source-units="{second}">切换。</p>'
    frame = dict(READ, start=second, end=second + 1, frames=[second + 0.1], audio=[])
    s = session(tmp_path, [
        ('{"action":"save"}\n' + DRAFT, [READ]),
        (newer, None),
        ('{"action":"submit"}', [frame]),
    ])
    s.run(None, video=movie.path, original=True)
    assert s.stages[1]["missing_frames"] == [second]
    assert "红灯" in (s.output / "request-3.txt").read_text()
    assert "红灯" in (s.output / "draft.txt").read_text()
    assert "切换" in (s.output / "report.html").read_text()


def test_original_releases_upload_before_optional_review(tmp_path, movie, monkeypatch):
    from video_report_agent.report_runtime import attempts

    draft = DRAFT + "<h2>试验</h2>" + f'<p data-source-units="5">{"变化" * 95}</p>' * 3
    s = session(tmp_path, [(draft, [READ])])
    generate = s.backend
    events = []

    def register(*args):
        s.original.remote.callback(events.append, "deleted")
        s.original.cleanup.callback(events.append, "local")
        return generate(*args)

    s.backend = register
    monkeypatch.setattr(attempts, "time_left", lambda: 100 if events else 125)
    s.run(None, video=movie.path, original=True)
    assert events == ["deleted", "local"]
    assert len(s.calls) == 1 and (s.output / "report.html").exists()


def test_light_original_keeps_frame_checks_and_reflows_only_embedded_images(
    tmp_path, movie, monkeypatch
):
    from video_report_agent.next_report.render import Article
    from video_report_agent.next_report.standard import render_standard
    from video_report_agent.report_runtime import original

    monkeypatch.setattr(original, "frame", lambda path, t, w: (t + 0.0005, b"synthetic"))
    draft = (
        DRAFT.replace("试车", "如何<em>试车</em>？")
        + '\n<h2>路口</h2>\n<p data-source-units="5">看指示灯。</p>\n'
        + '<p class="still-side" data-source-units="5">左侧亮起。</p>\n'
        + '<h2>过街</h2>\n<p class="still-compact" data-source-units="9">灯灭。</p>'
    )
    # A side-by-side caption still needs a frame, including during draft recovery.
    s = session(tmp_path, [(draft, [dict(READ, frames=[9.2])]), ('{"action":"submit"}', [READ])])
    article = s.run(None, video=movie.path, original=True, stills=True, attribution=ORIGIN)
    assert s.stages[0]["missing_frames"] == [5]
    prompt = (s.output / "request-1.txt").read_text()
    assert "交代全片范围" in prompt and "具体发现和意义" not in prompt
    assert "轻量图文精读" in prompt and "still-side" in prompt and "viewpoints" not in prompt
    html = (s.output / "report.html").read_text()
    assert 'class="masthead"' in html and "原片 00:20" in html and "分钟读完" in html
    assert "<em>试车</em>" in html and "<nav" not in html and "<audio" not in html
    assert 'class="split"' in html and 'data-layout="compact"' in html
    assert Article(html, article.source, imported=True).references == article.references
    wrong = s.original.evidence()
    wrong.header = [ORIGIN.replace("BV1qxn16yEvP", "BV2222222222")]
    with pytest.raises(ValueError, match="视频链接不一致"):
        Article(html, wrong, imported=True)
    hosted = render_standard(article, public=True, origin="音画直读", allow_stills=True)
    assert "<script" not in hosted and hosted.count('class="still-image"') == 2
    assert 'class="split"' in hosted and "player.bilibili.com" in hosted
    plain = render_standard(article, public=True, origin="音画直读")
    assert 'class="split"' not in plain and "data:image/jpeg" not in plain and "左侧亮起" in plain


@pytest.mark.parametrize(
    "kind", ["still", "still-side", "still-compact ", "still still-side", "still-pair"]
)
def test_still_layouts_protect_captions_during_text_edits(kind):
    from video_report_agent.report_runtime import factcheck, polish

    line = f'<p class="{kind}" data-source-units="unit-000005">亮起<strong>绿灯</strong>。</p>'
    assert not factcheck.eligible(line)
    assert not polish.editable(line)


def test_original_frame_pairs_preserve_both_captions_and_image_permissions(
    tmp_path, movie, monkeypatch
):
    from playwright.sync_api import sync_playwright

    from video_report_agent.next_report.light import render_light
    from video_report_agent.next_report.render import Article
    from video_report_agent.report_runtime import original

    monkeypatch.setattr(original, "frame", lambda path, t, w: (t + 0.0005, b"frame"))
    draft = (
        '{"action":"submit","visual":"比较灯色变化"}\n' + DRAFT + "<h2>指示灯</h2>"
        '<p class="still-pair" data-source-units="5">灯灭。</p>'
        '<p class="still-pair" data-source-units="9">灯亮。</p>'
        '<ol class="route"><li data-source-units="5">启动前</li>'
        '<li data-source-units="9">启动后</li></ol>'
        '<dl class="mapping"><div data-source-units="9"><dt>指示灯</dt><dd>绿色</dd></div></dl>'
    )
    s = session(tmp_path, [(draft, [READ])])
    article = s.run(None, video=movie.path, original=True, stills=True)
    prompt = (s.output / "request-1.txt").read_text()
    assert "still-pair" in prompt and '用 "visual"' in prompt
    assert 'class="mapping"' in prompt and "整篇可以不用" in prompt
    hosted = render_light(article, public=True, allow_stills=True)
    assert "<script" not in hosted and "比较灯色变化" not in hosted
    assert Article(hosted, article.source, imported=True).references == article.references
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(offline=True)
        page.set_content(hosted)
        assert page.locator(".frame-pair .still-time").all_text_contents() == ["00:05", "00:09"]
        assert page.locator("ol.route li").all_inner_texts() == ["启动前", "启动后"]
        assert page.locator("dl.mapping dd").inner_text() == "绿色"
        for width in (900, 390):
            page.set_viewport_size(dict(width=width, height=900))
            rows = page.locator(".frame-pair .moment").evaluate_all(
                "els => new Set(els.map(e => e.getBoundingClientRect().top)).size"
            )
            assert rows == (1 if width == 900 else 2)
            assert page.locator(".route li").first.evaluate(
                "el => getComputedStyle(el, '::before').borderLeftWidth"
            ) == "1px"
            dt, dd = [page.locator(f".mapping {tag}").bounding_box() for tag in ("dt", "dd")]
            assert (dt["x"] < dd["x"]) if width == 900 else (dt["y"] < dd["y"])
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    hidden = render_light(article, public=True, allow_stills=False)
    assert 'class="still-image"' not in hidden and "data:image/jpeg" not in hidden
    assert "灯亮。" in hidden and "灯灭。" in hidden
    article.stills.pop("unit-000009")
    for keep in (False, True):
        plain = render_light(article, public=True, allow_stills=keep)
        assert 'class="frame-pair"' not in plain and plain.count('class="still-image"') == int(keep)
        assert "灯亮。" in plain and "灯灭。" in plain


@pytest.mark.parametrize(
    "content, expected",
    [
        ("side pair pair", ["compact", "frame-pair"]),
        ("side chapter pair pair", ["compact", "frame-pair"]),
        ("pair pair chapter pair pair", ["frame-pair", "pair", "pair"]),
        ("pair pair chapter pair side", ["frame-pair", "pair", "split"]),
        ("pair chapter pair", ["pair", "pair"]),
        ("pair pair side", ["frame-pair", "compact"]),
    ],
)
def test_frame_pairs_compete_with_side_images_without_losing_frames(content, expected):
    from xml.etree import ElementTree as ET

    from video_report_agent.next_report.light import _pair_stills

    body = ET.Element("root")
    for kind in content.split():
        if kind == "chapter":
            ET.SubElement(body, "h2").text = "后续"
            continue
        if kind == "side":
            ET.SubElement(body, "p").text = "观察状态。"
        ET.SubElement(body, "div", {"class": "moment", "data-layout": kind})
    frames = body.findall("div")
    _pair_stills(body)
    assert body.findall(".//div[@class='moment']") == frames
    assert [n.get("data-layout") or n.get("class") for n in body.findall("div")] == expected


@pytest.mark.parametrize("brief", [True, False])
def test_original_is_independent_of_legacy_template_files(tmp_path, movie, monkeypatch, brief):
    from pathlib import Path

    from video_report_agent.next_report.light import render_light

    original_read = Path.read_text

    def read(path, *args, **kwargs):
        assert path.name not in (
            "standard.css", "standard.txt", "reader.html", "reader.js", "report-template.html",
        )
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    s = session(tmp_path, [(DRAFT.replace("试车", "试车{{BODY}}"), [READ])])
    s.brief = brief
    result = s.run(None, video=movie.path, original=True)
    assert len(s.calls) == 1
    page = (s.output / "report.html").read_text()
    assert "试车{{BODY}}" in page and 'class="masthead"' in page
    assert ("<script>" in page) == (not brief)
    assert "<script" not in render_light(result, public=True)


def test_long_original_preserves_frames_without_repeated_columns(tmp_path, movie, monkeypatch):
    from video_report_agent.next_report.render import Article
    from video_report_agent.report_runtime import original

    long = Movie(movie.path, 3900, 640, 360)
    monkeypatch.setattr(Movie, "open", lambda path: long)
    monkeypatch.setattr(original, "frame", lambda path, t, w: (t + 0.0005, b"frame"))
    seconds = [5, 300, 900, 1300, 1900, 3100, 3800]
    draft = DRAFT
    for i, sec in enumerate(seconds):
        if i in (0, 3, 4, 5, 6):
            draft += f"<h2>工序{i}</h2>"
        text = "操作" * (110 if i == 6 else 10)
        draft += (
            f'<p data-source-units="{sec}">{text}</p>'
            f'<p class="still-side" data-source-units="{sec}">画面{i}</p>'
        )
    reads = [dict(READ, end=3900, frames=seconds, audio=[[0, 3900]])]
    s = session(tmp_path, [(draft, reads)])
    result = s.run(None, video=movie.path, original=True, stills=True)
    html = (s.output / "report.html").read_text()
    prompt = (s.output / "request-1.txt").read_text()
    assert "原片 01:05:00" in html and "沿用原片讲述和展示的顺序" in prompt
    assert "按读者的问题" not in prompt and "连贯特稿" not in prompt
    assert "优先保留原顺序和分组" in prompt and "原编号、名称和适用版本" in prompt
    assert "原问题或任务、已知条件和所求" in prompt and "清晰原帧" in prompt
    assert html.count('class="moment"') == len(seconds)
    assert html.count('class="split') == 3
    assert html.count('class="split reverse"') == 1
    assert html.count('data-layout="compact"') == 4
    assert Article(html, result.source, imported=True).references == result.references


@pytest.mark.parametrize("change", ["fact", "time", "heading"])
def test_long_original_layout_preserves_every_paragraph(tmp_path, movie, monkeypatch, change):
    long = Movie(movie.path, 3000, 640, 360)
    monkeypatch.setattr(Movie, "open", lambda path: long)
    paragraphs = [
        f'<p data-source-units="{t}">{i} {"试车时亮起绿灯。" * 22}</p>'
        for i, t in enumerate((5, 600, 1800, 2900))
    ]
    draft = DRAFT + "\n<h2>信号</h2>\n" + "\n".join(paragraphs)
    reads = [dict(READ, end=3000, frames=[5.1, 601, 2900], audio=[[0, 3000]])]
    line = paragraphs[2].replace("绿灯", "红灯") if change == "fact" else paragraphs[2]
    attr = ' data-source-units="12"' if change == "time" else ""
    reply = '{"action":"revise","submit":true}\n@@ 6-6\n' + f'<h3{attr}>后来呢？</h3>\n' + line
    s = session(tmp_path, [(draft, reads), (reply, None)])
    result = s.run(None, video=movie.path, original=True)
    assert "严禁改动" in (s.output / "request-2.txt").read_text()
    layout = (s.output / "request-2.txt").read_text()
    assert "各级标题以短语或陈述句为主" in layout and "省去问号" in layout
    assert ("<h3" in result.html) == (change == "heading")
    assert "unit-000012" not in result.html
    assert result.html.count("绿灯") == draft.count("绿灯")
    assert "红灯" not in result.html


def test_original_brief_review_can_submit_without_standard_layout(tmp_path, movie):
    s = session(tmp_path, [
        ('{"action":"review"}\n' + DRAFT, [READ]), ('{"action":"submit"}', None)
    ])
    s.brief = True
    result = s.run(None, video=movie.path, original=True)
    assert [row["status"] for row in s.stages] == ["ok", "submitted"]
    assert "绿灯亮起" in result.html and "速览争取" in (s.output / "request-1.txt").read_text()


def test_original_body_emphasis_keeps_bold_and_marker_separate(tmp_path, movie):
    from playwright.sync_api import sync_playwright

    from video_report_agent.next_report.light import render_light
    from video_report_agent.next_report.render import Article

    draft = (
        '<h1>如何<em>试车</em></h1><p data-source-units="5">先看指示灯。</p>'
        '<h2>启动</h2><p data-source-units="5"><strong>指示灯。</strong>'
        '等到<em>绿灯亮起</em>再按键。</p>'
        '<ol><li data-source-units="9"><strong><em>松开</em></strong>开关，'
        '<em>等到<strong>灯灭</strong></em>。</li></ol>'
    )
    s = session(tmp_path, [(draft, [READ])])
    article = s.run(None, video=movie.path, original=True)
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(offline=True)
        for public in (True, False):
            html = render_light(article, public=public)
            assert Article(html, article.source, imported=True).references == article.references
            page.set_content(html)
            for width, theme in [(1220, "light"), (390, "dark")]:
                page.set_viewport_size(dict(width=width, height=800))
                page.locator("html").evaluate("(e, v) => e.dataset.reportTheme = v", theme)
                styles = page.locator("section strong, section em").evaluate_all(
                    """items => items.map(el => {
                        const s = getComputedStyle(el);
                        return [+s.fontWeight >= 600, s.backgroundImage !== 'none', s.fontStyle];
                    })"""
                )
                bold = [True, False, "normal"]
                marked = [False, True, "normal"]
                assert styles == [bold, marked, bold, bold, marked, [False, False, "normal"]]
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("brief", [True, False])
def test_original_light_components_keep_sources_and_reflow(tmp_path, movie, brief):
    from playwright.sync_api import sync_playwright

    from video_report_agent.next_report.light import render_light
    from video_report_agent.next_report.render import Article

    draft = (
        DRAFT + '<dl><div data-source-units="5"><dt>启动前</dt><dd>灯灭。</dd></div>'
        '<div data-source-units="9"><dt>启动后</dt><dd>绿灯亮起。</dd></div></dl>'
        '<ol start="3"><li data-source-units="5">转动钥匙。</li>'
        '<li data-source-units="9">检查仪表。</li></ol>'
        '<table><thead><tr><th>时间</th><th>颜色</th></tr></thead>'
        '<tbody><tr data-source-units="9"><td>9 秒</td><td>绿色</td></tr></tbody></table>'
    )
    s = session(tmp_path, [(draft, [READ])])
    s.brief = brief
    result = s.run(None, video=movie.path, original=True, stills=not brief)
    prompt = (s.output / "request-1.txt").read_text()
    assert prompt.count("单人自述保持第一人称视角") == 1
    assert "回读导语和各节" in prompt
    assert "按内容选用轻量结构" in prompt
    assert ('<dl class="comparison">' in prompt) == (not brief)
    assert ('<dl class="metrics">' in prompt) == (not brief)
    assert ('<ol class="steps">' in prompt) == (not brief)
    assert ("配图数量由内容决定" in prompt) == (not brief)
    assert "少量最有解释力" not in prompt and "不要每节都配图" not in prompt
    assert result.references == [[f"unit-{sec:06}"] for sec in (5, 5, 9, 5, 9, 9)]
    assert "<dt>视频简介" not in render_light(result)
    result.description = "介绍 <script>测试</script>"
    result.source.header = ["平台；作者；标题；https://example.org/" + "a" * 120]
    html = render_light(result, public=True, allow_stills=True)
    assert html.count("<details") == 1 and "<summary>更多详情</summary>" in html
    assert html.count("介绍 &lt;script&gt;") == 1
    assert ("中间可能不连续" in html) == (not brief)
    assert "<script" not in html and 'class="still-image"' not in html
    assert Article(html, result.source, imported=True).references == result.references
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(offline=True)
        page.set_content(html)
        for width in (320, 1360):
            page.set_viewport_size(dict(width=width, height=780))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            site = page.locator("footer").get_by_role("link", name="vreport.tri4t.xyz")
            assert site.is_visible() and site.get_attribute("href") == "https://vreport.tri4t.xyz"
            assert site.get_attribute("rel") == "noopener noreferrer"
            assert not page.locator("footer dl").is_visible()
            page.locator("footer summary").click()
            assert page.locator("footer dt").all_text_contents() == [
                "视频简介", "视频来源", "取材说明"
            ]
            assert page.locator("footer dd a").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert site.is_visible() and page.locator("footer details[open]").count() == 1
            page.locator("footer summary").click()
            assert page.locator("ol").get_attribute("start") == "3"
            assert page.locator("table th").first.inner_text() == "时间"
            dt, dd = [page.locator(tag).first.bounding_box() for tag in ("dt", "dd")]
            if width == 320:
                assert dt["y"] < dd["y"]
            else:
                assert dt["x"] < dd["x"]
            if brief:
                lead = page.locator("h1+p")
                assert lead.evaluate("p=>getComputedStyle(p).borderLeftWidth") == "4px"


def test_light_comparison_metrics_and_steps_keep_the_reading_order(tmp_path, movie):
    from playwright.sync_api import sync_playwright

    from video_report_agent.next_report.evidence import Evidence
    from video_report_agent.next_report.light import render_light
    from video_report_agent.next_report.render import Article

    order = Evidence.writing_rules(standard=True, original=True)
    assert '<dl class="comparison">' in order and '<ol class="steps">' in order
    pair = (
        '<div data-source-units="5"><dt>启动前</dt><dd>灯灭。</dd></div>'
        '<div data-source-units="9"><dt>启动后</dt><dd>绿灯亮起。</dd></div>'
    )
    numbers = "".join(
        f'<div data-source-units="9"><dt>{label}</dt><dd>{i} 秒</dd></div>'
        for i, label in enumerate(["甲", "第二次在相同条件下重新启动", "丙"], start=1)
    )
    draft = (
        DRAFT + '<h2>比较</h2>'
        + f'<dl class="comparison">{pair}</dl><dl class="metrics">{numbers}</dl>'
        + '<ol class="steps" start="2"><li data-source-units="5"><strong>启动</strong>。</li>'
        + '<li data-source-units="9">检查指示灯。</li></ol>'
        + f'<dl class="comparison">{pair}{pair}</dl>'
    )
    s = session(tmp_path, [(draft, [READ])])
    article = s.run(None, video=movie.path, original=True)
    with sync_playwright() as pw, pw.chromium.launch() as browser:
        page = browser.new_page(offline=True)
        for public in (True, False):
            html = render_light(article, public=public)
            assert Article(html, article.source, imported=True).references == article.references
            assert ("<script" not in html) == public
            page.set_content(html)
            assert page.locator(".steps").get_attribute("start") == "2"
            assert page.locator(".metrics dd").all_text_contents() == ["1 秒", "2 秒", "3 秒"]
            for width in (1360, 680, 390, 320):
                page.set_viewport_size({"width": width, "height": 940})
                rows = page.locator("main>section>dl").evaluate_all(
                    """groups => groups.map(g => new Set(
                        [...g.querySelectorAll('dd')].map(el => el.getBoundingClientRect().top)
                    ).size)"""
                )
                assert rows == ([1, 1, 4] if width >= 680 else [2, 3, 4])
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_transcript_rejects_zero_sample_before_opening_path(tmp_path, capsys):
    with pytest.raises(SystemExit):
        main(["--transcript", str(tmp_path / "unused"), "--sample-seconds", "0",
              "--output", str(tmp_path / "out")])
    assert "采样参数仅供直读使用" in capsys.readouterr().err
