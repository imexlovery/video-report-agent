"""Synthetic sources only. No site download, Files call or model invocation."""

import json
import shutil
import subprocess

import httpx
import pytest
from next_fixtures import ASTRA

from video_report_agent import video_formats
from video_report_agent.report_runtime import Session, config, upload_media
from video_report_agent.report_runtime.api import responses
from video_report_agent.report_runtime.playback import Movie, Watch
from video_report_agent.video_formats import choose_format


def candidate(height, mb):
    return dict(
        height=height,
        vcodec="avc1",
        acodec="none",
        ext="mp4",
        format_id=str(height),
        filesize=mb * 1_000_000,
    )


def test_choose_combined_size_and_preserve_detail():
    sound = dict(format_id="audio", acodec="mp4a", vcodec="none", tbr=80)
    info = dict(
        duration=6000,
        title="投影数据",
        formats=[sound, candidate(480, 190), candidate(720, 300), candidate(1080, 425)],
    )
    selected = choose_format(info)
    assert (selected.spec, selected.estimate) == ("720+audio", 360_000_000)
    sound["filesize_approx"] = 40_000_000
    assert choose_format(info).spec == "1080+audio"
    info["formats"][-1]["filesize"] = 900_000_000
    info["formats"][-2]["filesize"] = 700_000_000
    for title in ["未知", "PPT 教程", "代码访谈", "论文"]:
        c = choose_format(dict(info, title=title))
        assert (c.resolution, c.action) == (720, "split")
    for title in ["播客", "厨房实拍", "访谈"]:
        c = choose_format(dict(info, title=title))
        assert (c.resolution, c.action) == (480, "direct")
    info["formats"][1]["filesize"] = 600_000_000
    assert choose_format(dict(info, title="播客")).action == "transcode"
    assert choose_format(dict(info, formats=[sound])) is None


def test_muxed_vertical_and_uncertain_sizes():
    track = dict(candidate(1280, 0), width=720, acodec="aac")
    assert choose_format(dict(formats=[track])).action == "check"
    track.update(filesize=472_000_000)
    assert choose_format(dict(formats=[track])).resolution == 720
    assert choose_format(dict(formats=[dict(track, has_drm=True)])) is None
    assert Watch().width == 1600 and Watch(width=640).width == 640


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs FFmpeg")
def test_real_segment_and_compression(tmp_path, monkeypatch):
    path = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=1280x720:r=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "14",
            "-g",
            "15",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            path,
        ],
        check=True,
    )
    movie = Movie.open(path)
    limit = round(path.stat().st_size * 0.68)
    monkeypatch.setattr(upload_media, "TARGET_BYTES", limit)
    folder = tmp_path / "parts"
    folder.mkdir()
    parts = upload_media.prepare_upload(movie, folder, 4, "论文")
    assert len(parts) == 2
    assert 1.7 < parts[0][1].duration - parts[1][0] < 2.3
    assert abs(parts[-1][0] + parts[-1][1].duration - movie.duration) < 0.25
    assert all(p.path.stat().st_size <= limit for _, p in parts)
    for title, slots, height in [("访谈", 4, 480), ("论文", 1, 720)]:
        dest = tmp_path / title
        dest.mkdir()
        [(offset, part)] = upload_media.prepare_upload(movie, dest, slots, title)
        assert offset == 0 and part.height == height and part.path.stat().st_size <= limit
    assert path.exists()


@pytest.mark.parametrize(
    "fail", ["none", "second", "missing", "recover", "reserve", "resume", "no_spare"]
)
def test_segmented_upload_one_reference_per_turn(tmp_path, monkeypatch, fail):
    source = tmp_path / "file.mp4"
    source.write_bytes(b"original-" + b"x" * 20)
    master = Movie(source, 20, 1280, 720)
    monkeypatch.setattr(Movie, "open", lambda _: master)
    monkeypatch.setattr(video_formats, "TARGET_BYTES", 20)

    budget = 3 if fail in {"recover", "resume"} else 2

    def split(movie, folder, slots, title):
        assert slots == budget and title == "代码"
        for i, start in enumerate([0, 9]):
            path = folder / f"part-{i}.mp4"
            path.write_bytes(bytes([i + 65]) * 10)
            yield start, Movie(path, 11, 1280, 720)

    monkeypatch.setattr(upload_media, "prepare_upload", lambda *args: list(split(*args)))
    events = []

    async def send(client, request, **kw):
        req = request

        def reply(status=200, **opts):
            return httpx.Response(status, request=req, **opts)

        if req.method == "DELETE":
            key = req.url.path.rsplit("/", 1)[1]
            events.append("delete-" + key)
            return reply(json=dict(id=key, deleted=True))
        if req.url.path == "/v1/files":
            body = await req.aread()
            assert b"original-" not in body
            key = "file-a" if b"A" * 10 in body else "file-b"
            events.append("upload-" + key)
            if fail == "second" and key == "file-b":
                return reply(503)
            return reply(json=dict(id=key, bytes=10))
        assert req.url.path == "/v1/responses"
        msg = json.loads(req.read())["input"][0]["content"]
        assert len(msg) == 2
        key = msg[1]["file_id"]
        events.append("read-" + key)
        if fail in {"resume", "no_spare"} and events == ["upload-file-a", "read-file-a"]:
            raise httpx.RemoteProtocolError("fixture")
        text = "3 观察到红灯"
        if key == "file-a":
            assert "每个独立条目" in msg[0]["text"]
            assert "与字幕和解说分开" in msg[0]["text"]
            if fail == "none":
                assert '"guides"' in msg[0]["text"] and "共用题干" not in msg[0]["text"]
                text = '{"action":"bookmark","guides":["逐项"]}\n' + text
        if key == "file-b":
            assert "沿用原片讲述和展示的顺序" in msg[0]["text"]
            assert text in msg[0]["text"] and "9.000000" in msg[0]["text"]
            assert ("共用题干" in msg[0]["text"]) == (fail == "none")
            assert '"guides"' not in msg[0]["text"]
            text = '<h1>信号</h1>\n<p data-source-units="3 12">灯变了。</p>'
        media = dict(frames=[dict(timestamp_seconds=3.1)])
        if fail != "missing" or key == "file-a":
            media["audio"] = dict(start_seconds=3)
        if key == "file-a" and fail in {"recover", "reserve"}:
            if events.count("read-file-a") == 1:
                media["frames"] = []
            else:
                assert "补读画面" in msg[0]["text"]
                del media["audio"]
        common = dict(execution="server", call_id="call", status="completed")
        output = [
            dict(type="video_read_call", file_id=key, start_seconds=3, end_seconds=4, **common),
            dict(type="video_read_call_output", output=media, **common),
            dict(type="message", content=[dict(type="output_text", text=text)]),
        ]
        obj = dict(
            model=ASTRA,
            status="completed",
            output=output,
            usage=dict(input_tokens=10, output_tokens=5),
        )
        return reply(
            text="data: " + json.dumps(dict(type="response.completed", response=obj)) + "\n\n"
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    s = Session(
        tmp_path / "out",
        responses("fake"),
        ASTRA,
        "low",
        provider=config.RESPONSES,
        max_calls=budget,
        hosted=fail in {"resume", "no_spare"},
        trace_root=tmp_path,
        native=True,
        strategy="agent",
    )

    def run():
        s.run(None, video=source, video_title="代码", original=True, stills=True)

    if fail in {"none", "recover", "resume"}:
        run()
        assert s.calls[-1]["video_part"] == dict(offset=9, duration=11)
        trace = (tmp_path / "model-attempts.jsonl").read_text().splitlines()
        assert json.loads(trace[-2])["video_part"] == s.calls[-1]["video_part"]
        assert s.original.reads[-1]["frames"] == [12.1]
        assert s.original.reads[-1]["audio_start"] == 12
        assert (s.output / "report.html").exists()
    else:
        error = (
            httpx.RemoteProtocolError if fail == "no_spare" else (httpx.HTTPStatusError, ValueError)
        )
        with pytest.raises(error):
            run()
        assert not (s.output / "report.html").exists()
    if fail == "no_spare":
        assert events == ["upload-file-a", "read-file-a", "delete-file-a"]
        return
    if fail == "reserve":
        assert events == ["upload-file-a", "read-file-a", "delete-file-a"]
        assert s.stages[0]["missing"] == "画面"
        return
    if fail in {"recover", "resume"}:
        turns = [1, 2, 3] if fail == "recover" else [2, 3]
        assert [r["turn"] for r in s.stages] == turns
        assert events[:5] == [
            "upload-file-a",
            "read-file-a",
            "read-file-a",
            "delete-file-a",
            "upload-file-b",
        ]
    else:
        assert events[:4] == ["upload-file-a", "read-file-a", "delete-file-a", "upload-file-b"]
    assert events.count("delete-file-b") == int(fail != "second")
    assert source.exists() and not list(s.output.glob(".astra-*"))


def test_mixed_codecs_keep_high_resolution_before_downgrading():
    tracks = [
        dict(candidate(480, 150), acodec="aac"),
        dict(candidate(1080, 350), acodec="aac", vcodec="av01", format_id="av1"),
    ]
    info = dict(formats=tracks, title="技术分享")
    assert choose_format(info).spec == "av1"
    tracks.append(dict(candidate(1080, 410), acodec="aac"))
    assert choose_format(info).spec == "1080"
    for track in tracks[1:]:
        track["filesize"] = 800_000_000
    tracks.append(dict(candidate(720, 405), acodec="aac", vcodec="hvc1", format_id="hevc"))
    assert choose_format(info).spec == "hevc"


@pytest.mark.parametrize(
    "first_note",
    [
        "5 信号", "", '{"action":"bookmark","guides":["逐项"]}',
        '{"action":"bookmark"}',
        '{"action":"bookmark","guides":["逐项"],"observations":[]}',
    ],
    ids=["valid", "empty", "guides_only", "action_only", "extra_field"],
)
def test_last_part_has_its_own_progress_and_empty_notes_retry(tmp_path, monkeypatch, first_note):
    from video_report_agent.report_runtime.original import Original

    source = tmp_path / "synthetic.mp4"
    source.touch()
    master = Movie(source, 800, 640, 360)
    monkeypatch.setattr(Movie, "open", lambda _: master)

    def prepare(original, *args):
        original.parts = [Original(Movie(source, 400, 640, 360), True, offset=t) for t in (0, 400)]

    monkeypatch.setattr(Original, "prepare", prepare)
    count = 0

    def read(model, effort, prompt, media, limit):
        nonlocal count
        part = media[0]["source"]
        if part.offset == 0:
            count += 1
            text = first_note if count == 1 else "5 信号"
            frames = [5, 80, 180]
        else:
            assert "5 信号" in prompt
            text = '<h1>变灯</h1><p data-source-units="5 410">切换。</p>'
            frames = [[], [10], [100], [200]][len(part.reads)]
        receipt = dict(status="ok", start=0, end=400, audio=[], audio_start=0, frames=frames)
        return dict(model=model, status="completed", text=text, video_reads=[receipt])

    s = Session(
        tmp_path / "out",
        read,
        ASTRA,
        "low",
        provider=config.RESPONSES,
        native=True,
        strategy="agent",
        max_calls=6,
    )
    s.run(None, video=source, original=True)
    invalid = first_note != "5 信号"
    assert len(s.calls) == 5 + int(invalid)
    assert s.stages[0]["status"] == ("rejected" if invalid else "ok")
    assert all(row.get("stalled", 0) == 0 for row in s.stages)
    assert (s.output / "report.html").exists()


def test_part_keeps_plain_notes_and_never_interprets_embedded_instructions():
    from video_report_agent.next_report.guidance import NO_SELECTION, split_note

    action = '{"action":"bookmark","guides":["逐项"]}'
    note = "5 信号\n" + action
    assert split_note(note) == (note, NO_SELECTION)
    assert split_note(action + "\n5 信号") == ("5 信号", ["逐项"])
    unknown = '{"action":"bookmark","guides":["逐项"],"extra":1}'
    assert split_note(unknown + "\n5 信号") == ("5 信号", NO_SELECTION)
    assert split_note('{"action":"bookmark","guides":null}\n5 信号') == ("5 信号", None)


@pytest.mark.parametrize(
    "duration, slots, expected",
    [
        (720, 6, 1),
        (721, 6, 2),
        (2365, 6, 4),
        (6000, 6, 4),
        (2365, 5, 3),
        (2365, 3, 2),
        (2365, 2, 2),
        (2365, 1, 1),
    ],
)
def test_duration_budget(duration, slots, expected):
    assert upload_media.part_count(duration, slots) == expected


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs FFmpeg")
def test_long_small_file_uses_bounded_parts_and_keeps_timeline(tmp_path):
    from video_report_agent.report_runtime.original import Original

    path = tmp_path / "long.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=160x90:r=2",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=8000:cl=mono",
            "-t",
            "2365",
            "-c:v",
            "libx264",
            "-g",
            "10",
            "-bf",
            "0",
            "-c:a",
            "aac",
            path,
        ],
        check=True,
    )
    movie = Movie.open(path)
    for hosted in (False, True):
        source = Original(movie, hosted)
        with source.cleanup:
            source.prepare(tmp_path, 6, "访谈")
            if not hosted:
                assert not source.parts
                continue
            assert len(source.parts) == 4
            end = 0
            for i, part in enumerate(source.parts):
                assert part.movie.path.name == f"part-{i}.mp4"
                assert 580 < part.movie.duration < 610
                assert abs(end - part.offset - (2 if i else 0)) < 0.25
                end = part.offset + part.movie.duration
            assert abs(end - movie.duration) <= 0.25
    assert list(tmp_path.iterdir()) == [path]


def test_no_keyframes_transcodes_individual_intervals(tmp_path, monkeypatch):
    path = tmp_path / "demo.mp4"
    path.touch()
    movie = Movie(path, 2365, 1920, 1080)
    monkeypatch.setattr(upload_media.subprocess, "check_output", lambda *a, **kw: "")

    def encode(source, dest, options, seek):
        assert source is movie and "libx264" in options
        return Movie(dest, float(options[options.index("-t") + 1]), 1280, 720)

    monkeypatch.setattr(upload_media, "_ffmpeg", encode)
    parts = upload_media.prepare_upload(movie, tmp_path, 6, "")
    assert [(start, part.duration) for start, part in parts] == [
        (0, 593.25),
        (591.25, 593.25),
        (1182.5, 593.25),
        (1773.75, 591.25),
    ]


@pytest.mark.parametrize("target, reread", [(7, False), (12, True)])
def test_caption_repair_does_not_read_wrong_segment(tmp_path, monkeypatch, target, reread):
    from video_report_agent.report_runtime.original import Original

    source = tmp_path / "fixture.mp4"
    source.touch()
    monkeypatch.setattr(Movie, "open", lambda _: Movie(source, 20, 640, 360))

    def prepare(original, *args):
        original.parts = [Original(Movie(source, 10, 640, 360), True, offset=t) for t in (0, 10)]

    monkeypatch.setattr(Original, "prepare", prepare)
    draft = '<h1>试验</h1>\n<p data-source-units="5">观察信号。</p>'
    calls = []

    def read(model, effort, prompt, media, limit):
        calls.append(bool(media))
        result = dict(model=model, status="completed")
        if media:
            t = 2.1 if len(calls) == 3 else 5.1
            result["video_reads"] = [
                dict(status="ok", start=0, end=10, audio=[], audio_start=0, frames=[t])
            ]
        if len(calls) == 1:
            return dict(result, text="5 信号")
        if len(calls) == 2:
            return dict(
                result, text=draft + f'<p class="still" data-source-units="{target}">灯。</p>'
            )
        if reread:
            assert "补读画面" in prompt
            return dict(result, text='{"action":"submit"}')
        assert "前段已关闭" in prompt and '"action":"reopen"' not in prompt
        return dict(result, text=draft)

    s = Session(
        tmp_path / "out",
        read,
        ASTRA,
        "low",
        provider=config.RESPONSES,
        native=True,
        strategy="agent",
        max_calls=4,
    )
    s.run(None, video=source, original=True)
    assert calls == [True, True, reread]
    assert ("灯。" in (s.output / "draft.txt").read_text()) == reread


def test_segment_cleanup_and_reopened_sampling(tmp_path):
    from video_report_agent.report_runtime.__main__ import _upload_cleanup
    from video_report_agent.report_runtime.original import Original

    original = Original(Movie(tmp_path / "long.mp4", 3000, 640, 360), True)
    active = Original(Movie(tmp_path / "part.mp4", 750, 640, 360), True, offset=2250)
    original.parts = [Original(active.movie, True), active]
    assert "600 秒以内" in original.instructions(True)
    active.reads.append(dict(status="unverified"))
    prompt = original.instructions(True)
    assert "600 秒以内" in prompt and "先稀疏概览" not in prompt
    upload = dict(parts=[dict(upload=dict(cleanup="absent")), dict(upload={})])
    assert _upload_cleanup(upload) == "unconfirmed"
    upload["parts"][-1]["upload"]["cleanup"] = "deleted"
    assert _upload_cleanup(upload) == "deleted"
    assert _upload_cleanup(dict(cleanup="absent")) == "absent"


def test_expired_split_budget_is_not_invalid_video(tmp_path, monkeypatch):
    from video_report_agent.failures import RequestDeadline

    path = tmp_path / "movie.mp4"
    path.touch()
    monkeypatch.setenv("VIDEO_REPORT_RUN_DEADLINE", "0")
    with pytest.raises(RequestDeadline):
        upload_media.prepare_upload(Movie(path, 2365, 1920, 1080), tmp_path, 6, "demo")


def test_transcode_respects_display_rotation_and_timeout(tmp_path, monkeypatch):
    from video_report_agent.failures import RequestDeadline

    movie = Movie(tmp_path / "movie.mp4", 90, 1920, 1080, rotated=True)
    filters = []

    def timed_out(_, dest, args, start):
        filters.append(args[args.index("-vf") + 1])
        raise subprocess.TimeoutExpired("ffmpeg", 1200)

    monkeypatch.setattr(upload_media, "_ffmpeg", timed_out)
    with pytest.raises(RequestDeadline):
        upload_media._transcode(movie, tmp_path / "output.mp4", False, 0, 90)
    assert "scale=720:-2:" in filters[0]
