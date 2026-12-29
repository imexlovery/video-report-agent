"""Fill report content that is owned by the local report pipeline."""

from __future__ import annotations

import html
import json
import re
from html.parser import HTMLParser
from pathlib import Path

VIDEO_DESCRIPTION_PLACEHOLDER = "{{VIDEO_DESCRIPTION}}"
VIDEO_DESCRIPTION_START = "<!-- VIDEO_DESCRIPTION_START -->"
VIDEO_DESCRIPTION_END = "<!-- VIDEO_DESCRIPTION_END -->"


def video_description(metadata: object) -> str | None:
    description = metadata.get("description") if isinstance(metadata, dict) else None
    return description if isinstance(description, str) and description.strip() else None


def _read_video_description(run_dir: Path) -> str | None:
    for metadata_path in (run_dir / "input.json", run_dir / "download" / "source.info.json"):
        if not metadata_path.is_file():
            continue
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {metadata_path}") from exc
        if description := video_description(metadata):
            return description
    return None


class ReportTemplateError(ValueError):
    """The generated document cannot be delivered with the selected template."""


class _ReportBody(HTMLParser):
    """Check the document envelope and prose without rendering or running scripts."""

    def __init__(self, packaged: bool):
        super().__init__()
        self.packaged = packaged
        self.envelope = []
        self.ignored = []
        self.has_text = False

    def handle_starttag(self, tag, attrs):
        if not self.ignored and tag in {"html", "body"}:
            self.envelope.append(tag)
        if tag in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
                   "meta", "param", "source", "track", "wbr"}:
            return
        if (self.ignored
                or tag in {"script", "style", "template", "noscript", "textarea", "title"}
                or "hidden" in dict(attrs)
                or self.packaged and tag in {"header", "nav", "footer", "details", "button",
                                             "h1", "h2", "h3", "h4", "h5", "h6"}):
            self.ignored.append(tag)

    def handle_endtag(self, tag):
        if tag in self.ignored:
            while self.ignored.pop() != tag:
                pass
        elif not self.ignored and tag in {"body", "html"}:
            self.envelope.append("/" + tag)

    def handle_data(self, data):
        if (self.packaged and not any(tag in {"script", "style"} for tag in self.ignored)
                and re.search(r"\{\{(?:TITLE|SUBTITLE|LEAD|ATTRIBUTION|BODY|SOURCES)\}\}", data)):
            raise ReportTemplateError("report.html contains an unfilled template field")
        if not self.ignored and self.envelope == ["html", "body"] and data.strip():
            self.has_text = True


def validate_report(content: str, *, packaged: bool) -> None:
    boundary = _boundary_span(content)
    if boundary:
        content = content[:boundary[0]] + content[boundary[1]:]
    parser = _ReportBody(packaged)
    parser.feed(content)
    parser.close()
    if parser.envelope != ["html", "body", "/body", "/html"] or not parser.has_text:
        raise ReportTemplateError("report.html is not a complete HTML document with body text")


def _boundary_span(report_html: str) -> tuple[int, int] | None:
    start_count = report_html.count(VIDEO_DESCRIPTION_START)
    end_count = report_html.count(VIDEO_DESCRIPTION_END)
    if start_count != end_count:
        raise ReportTemplateError(
            "Malformed video description boundaries: start/end markers do not match"
        )
    if start_count > 1:
        raise ReportTemplateError("Duplicate video description boundaries")
    if start_count == 0:
        return None

    start = report_html.index(VIDEO_DESCRIPTION_START)
    end = report_html.index(VIDEO_DESCRIPTION_END)
    if end < start:
        raise ReportTemplateError(
            "Malformed video description boundaries: end marker precedes start marker"
        )
    return start, end + len(VIDEO_DESCRIPTION_END)


_DESCRIPTION_ROW = '<dt>视频简介</dt><dd class="video-description-text">'


def _render_video_description(description: str, *, as_row: bool = False) -> str:
    escaped = html.escape(description)
    if as_row:
        return (
            f"{VIDEO_DESCRIPTION_START}\n{_DESCRIPTION_ROW}{escaped}</dd>\n"
            f"{VIDEO_DESCRIPTION_END}"
        )
    return (
        f"{VIDEO_DESCRIPTION_START}\n"
        "<details><summary>视频简介（展开）</summary>"
        f'<div class="video-description-text">{escaped}</div></details>\n'
        f"{VIDEO_DESCRIPTION_END}"
    )


def fill_video_description(report_path: Path, run_dir: Path) -> None:
    """Fill or remove the template's video-description region in ``report_path``.

    The source metadata is always read from ``run_dir``.  The generated region is
    delimited by comments so a later inspection can apply the same transformation
    to a copy without accumulating another disclosure block.
    """

    report_path = Path(report_path)
    run_dir = Path(run_dir)
    report_html = report_path.read_text(encoding="utf-8")
    boundary = _boundary_span(report_html)

    # A placeholder inside an already-filled description is user content.  Count
    # placeholders only outside the owned region so filling remains idempotent.
    placeholder_html = report_html
    if boundary is not None:
        placeholder_html = report_html[: boundary[0]] + report_html[boundary[1] :]
    placeholder_count = placeholder_html.count(VIDEO_DESCRIPTION_PLACEHOLDER)
    if placeholder_count > 1:
        raise ReportTemplateError("Duplicate {{VIDEO_DESCRIPTION}} placeholders")
    if boundary is not None and placeholder_count:
        raise ReportTemplateError("Video description has both a boundary and a placeholder")

    description = _read_video_description(run_dir)
    if description is None:
        if boundary is not None:
            report_html = report_html[: boundary[0]] + report_html[boundary[1] :]
        elif placeholder_count:
            report_html = report_html.replace(VIDEO_DESCRIPTION_PLACEHOLDER, "")
        else:
            return
    elif boundary is not None:
        # A brief report owns a row inside its single disclosure, not another details block.
        row = report_html[boundary[0] + len(VIDEO_DESCRIPTION_START):boundary[1]].lstrip()
        report_html = (
            report_html[: boundary[0]]
            + _render_video_description(description, as_row=row.startswith(_DESCRIPTION_ROW))
            + report_html[boundary[1] :]
        )
    elif placeholder_count == 1:
        report_html = report_html.replace(
            VIDEO_DESCRIPTION_PLACEHOLDER, _render_video_description(description)
        )
    else:
        raise ReportTemplateError(
            "Non-empty video description requires one {{VIDEO_DESCRIPTION}} placeholder "
            "or a complete boundary"
        )

    report_path.write_text(report_html, encoding="utf-8")
