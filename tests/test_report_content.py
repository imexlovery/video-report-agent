import html
import json

import pytest

from video_report_agent.report_content import (
    VIDEO_DESCRIPTION_END,
    VIDEO_DESCRIPTION_PLACEHOLDER,
    VIDEO_DESCRIPTION_START,
    fill_video_description,
    validate_report,
)


def make_run(tmp_path, description_marker=True):
    (tmp_path / "download").mkdir()
    if description_marker:
        (tmp_path / "download/source.info.json").write_text(
            json.dumps({"description": description_marker})
        )
    report = tmp_path / "report.html"
    report.write_text(f"<html><body>{VIDEO_DESCRIPTION_PLACEHOLDER}<p>正文</p></body></html>")
    return report


def test_fills_escaped_multiline_description_and_is_idempotent(tmp_path):
    raw = "  第一行 <b>原文</b> &\nhttps://example.com/" + "x" * 300 + "  "
    report = make_run(tmp_path, raw)
    before = report.read_text()

    fill_video_description(report, tmp_path)
    filled = report.read_text()
    fill_video_description(report, tmp_path)

    assert report.read_text() == filled
    assert filled.count(VIDEO_DESCRIPTION_START) == 1
    assert filled.count(VIDEO_DESCRIPTION_END) == 1
    assert f'<div class="video-description-text">{html.escape(raw)}</div>' in filled
    assert "<b>原文</b>" not in filled
    assert before != filled


@pytest.mark.parametrize("platform", ["bilibili", "youtube", "douyin", "xiaohongshu"])
def test_task_metadata_description_wins_over_download_metadata(tmp_path, platform):
    report = make_run(tmp_path, "旧简介")
    (tmp_path / "input.json").write_text(json.dumps({
        "video_id": platform + "-fixture", "description": "简介 <原文>\n第二行",
    }))
    fill_video_description(report, tmp_path)
    assert "简介 &lt;原文&gt;\n第二行" in report.read_text()
    assert "旧简介" not in report.read_text()


def test_empty_task_description_falls_back_to_download(tmp_path):
    report = make_run(tmp_path, "下载简介")
    (tmp_path / "input.json").write_text('{"description":" "}')
    fill_video_description(report, tmp_path)
    assert "下载简介" in report.read_text()


@pytest.mark.parametrize("metadata", [{}, {"description": "   "}, {"description": 123}])
def test_empty_missing_or_non_string_description_is_omitted(tmp_path, metadata):
    report = make_run(tmp_path, True)
    (tmp_path / "download/source.info.json").write_text(json.dumps(metadata))

    fill_video_description(report, tmp_path)

    assert VIDEO_DESCRIPTION_PLACEHOLDER not in report.read_text()
    assert VIDEO_DESCRIPTION_START not in report.read_text()


def test_bad_json_is_explicit_error(tmp_path):
    report = make_run(tmp_path, True)
    (tmp_path / "download/source.info.json").write_text("{")

    with pytest.raises(ValueError, match="Invalid JSON.*source.info.json"):
        fill_video_description(report, tmp_path)


def test_non_empty_description_requires_one_placeholder_or_boundary(tmp_path):
    report = make_run(tmp_path, "简介")
    report.write_text("<html><body><p>正文</p></body></html>")

    with pytest.raises(ValueError, match="requires one"):
        fill_video_description(report, tmp_path)


def test_duplicate_placeholder_and_malformed_boundary_are_errors(tmp_path):
    report = make_run(tmp_path, True)
    report.write_text(f"{VIDEO_DESCRIPTION_PLACEHOLDER}{VIDEO_DESCRIPTION_PLACEHOLDER}")
    with pytest.raises(ValueError, match="Duplicate"):
        fill_video_description(report, tmp_path)

    report.write_text(f"{VIDEO_DESCRIPTION_START}<details>")
    with pytest.raises(ValueError, match="boundaries"):
        fill_video_description(report, tmp_path)


def test_no_description_without_placeholder_leaves_report_untouched(tmp_path):
    report = make_run(tmp_path, True)
    report.write_text("<html><body><p>正文</p></body></html>")
    (tmp_path / "download/source.info.json").write_text("{}")
    original = report.read_text()

    fill_video_description(report, tmp_path)

    assert report.read_text() == original


def test_custom_template_can_use_its_own_header_and_literals():
    validate_report("<HTML><BODY><header>解释 {{BODY}}</header></BODY></HTML>", packaged=False)


def test_user_description_is_not_a_template_field(tmp_path):
    report = make_run(tmp_path, "{{BODY}}")
    fill_video_description(report, tmp_path)
    validate_report(report.read_text(), packaged=True)
