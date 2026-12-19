"""Rebuild an article from text and a small set of semantic tags, never raw markup."""

import re
from html import escape
from html.parser import HTMLParser
from pathlib import Path

from ..report_content import _render_video_description
from .evidence import Evidence

URL = re.compile(r"""https?://[^\s<>"']+""")
TAGS = set("""
    header section article div h1 h2 h3 h4 p strong em b i ol ul li dl dt dd span small
    table caption colgroup col thead tbody tfoot tr th td code pre sub sup var blockquote
""".split())
INLINE = {"strong", "em", "b", "i", "code", "var", "span", "small", "sub", "sup"}
BINDABLE = set("h3 article p li div tr th td pre blockquote dd dt table ol ul figure".split())
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr"}
DECORATION = {"meta", "section-time", "num"}
STILL_LAYOUTS = {"still-side": "side", "still-compact": "compact", "still-pair": "pair"}
MEDIA_CLASSES = {"diagram", "still", *STILL_LAYOUTS}
COMPONENTS = {"callout", "keyline", "stat", "value", "mapping-row", "mapping-arrow"}
PARENTS = {
    "colgroup": {"table"}, "col": {"colgroup", "table"},
    "thead": {"table"}, "tbody": {"table"}, "tfoot": {"table"}, "caption": {"table"},
    "tr": {"table", "thead", "tbody", "tfoot"}, "td": {"tr"}, "th": {"tr"}, "li": {"ol", "ul"},
}


def _semantics(tag, attr):
    """Preserve cell associations and list numbering, never arbitrary attribute values."""
    result = ""
    if tag == "th" and attr.get("scope") in {"row", "col", "rowgroup", "colgroup"}:
        result += f' scope="{attr["scope"]}"'
    if tag == "ol" and "reversed" in attr:
        result += ' reversed="reversed"'
    if tag == "ol" and attr.get("type") in {"1", "a", "A", "i", "I"}:
        result += f' type="{attr["type"]}"'
    numbers = {
        "td": ("colspan", "rowspan"), "th": ("colspan", "rowspan"),
        "colgroup": ("span",), "col": ("span",), "ol": ("start",), "li": ("value",),
    }
    for key in numbers.get(tag, ()):
        if key in attr:
            value = (attr[key] or "").strip()
            pattern = r"-?[0-9]+" if key in {"start", "value"} else r"[0-9]+"
            if not re.fullmatch(pattern, value):
                raise ValueError(f"无效的数字属性 {key}")
            result += f' {key}="{value}"'
    return result


class Article(HTMLParser):
    def __init__(self, draft: str, source: Evidence, *, imported: bool, standard=False):
        self.standard = standard
        self.diagram_url = ""
        self.stills = {}
        self.description = ""
        super().__init__()
        self.source = source
        self.document = imported and bool(re.match(r"\s*<(?:!doctype\s+html|html\b)", draft, re.I))
        self.inside = not self.document
        self.skip = 0
        self.meta_text = None
        self.stack = []
        self.out = []
        self.titles = []
        self.bindings = 0
        self.references = []
        self.paragraphs = 0
        try:
            self.feed(draft)
            self.close()
        except ValueError as exc:
            raise ValueError(f"第 {self.getpos()[0]} 行：{exc}") from None
        if self.stack or self.skip or (self.document and self.inside):
            raise ValueError("报告标签未闭合")
        if not self.titles or not self.paragraphs:
            raise ValueError("需要一个标题和非空正文段落")
        if not imported and not self.bindings:
            raise ValueError("新稿没有来源绑定")
        self.html = "".join(self.out)
        if standard:
            from .standard import parse_body

            self.body = parse_body(self.html)

    def review_notes(self):
        from .standard import review_notes

        return review_notes(self)

    def _references(self, tag, attrs):
        refs = [v for k, v in attrs if k in ("data-source-units", "data-source-evidence")]
        if not refs:
            return ""
        if tag not in BINDABLE or any(not v or not v.strip() for v in refs):
            raise ValueError(f"请在正文段落、列表项或表格行上提供有效来源，检查 <{tag}>")
        ids = list(dict.fromkeys(" ".join(refs).split()))
        unknown = set(ids) - self.source.units.keys() - self.source.observations.keys()
        if unknown:
            raise ValueError("找不到引用的来源 " + ", ".join(sorted(unknown)))
        self.bindings += 1
        self.references.append(ids)
        result = ""
        for name, known in (("units", self.source.units), ("evidence", self.source.observations)):
            group = [uid for uid in ids if uid in known]
            if group:
                result += f' data-source-{name}="{" ".join(group)}"'
        return result

    def _check_source(self, content):
        known = URL.findall("\n".join(self.source.header))
        found = URL.findall(content)
        if known and found and known[-1].rstrip("/") != found[-1].rstrip("/"):
            raise ValueError("原报告与转写的视频链接不一致")

    def handle_startendtag(self, tag, attrs):
        if tag in VOID:
            self.handle_starttag(tag, attrs)
        else:
            super().handle_startendtag(tag, attrs)

    def handle_starttag(self, tag, attrs):
        if not self.inside:
            if tag == "main":
                self.inside = True
            return
        attr = dict(attrs)
        classes = set((attr.get("class") or "").split())
        # Legacy page chrome is replaced. Unsupported content fails instead of disappearing.
        if self.document and "meta" in classes and (not self.skip or tag == "dd"):
            self.meta_depth = self.skip
            self.meta_text = []
        if self.meta_text is not None and tag == "a":
            self._check_source(attr.get("href") or "")
        if self.skip or (self.document and (
            tag in {"nav", "footer", "details", "script", "style"} or classes & DECORATION
            or (tag == "button" and "open" in classes and "hidden" in attr)
            or (tag == "meter" and attr.get("aria-hidden") == "true")
            or (tag == "img" and "next-diagram" in classes and
                (attr.get("src") or "").startswith("data:image/svg+xml;base64,"))
            or (tag == "img" and "still-image" in classes and
                (attr.get("src") or "").startswith("data:image/jpeg;base64,"))
            or (tag == "span" and "still-time" in classes)
        )):
            if tag not in VOID:
                self.skip += 1
            return
        if tag == "br":
            self.out.append("<br>")
            return
        if self.standard and len(self.stack) >= 80:
            raise ValueError("正文嵌套过深，请改用并列条目")
        exported_figure = self.document and (
            (tag == "figure" and "data-report-diagram" in attr) or
            (tag == "figcaption" and self.stack and self.stack[-1][0] == "figure")
        )
        if (tag not in TAGS and not exported_figure) or "data-source-frames" in attr:
            raise ValueError(f"不支持的正文或画面绑定 <{tag}>")
        parent = self.stack[-1][0] if self.stack else ""
        if (tag in PARENTS and parent not in PARENTS[tag]) or (
            parent in INLINE | {"p", "h1", "h2", "h3", "h4"} and tag not in INLINE
        ):
            raise ValueError(f"正文标签嵌套无效 <{parent}> <{tag}>")
        if (tag == "h1" and self.titles) or (
            not self.titles and tag not in {"article", "header", "h1"}
        ):
            raise ValueError("正文须以唯一的 h1 开始")
        attributes = self._references(tag, attrs) + _semantics(tag, attr)
        if tag == "col":
            self.out.append(f"<col{attributes}>")
            return
        if self.standard:
            from .standard import component_for

            light = self.source.original_duration is not None
            component = component_for(tag, classes, light=light)
            if tag == "p" and light:
                for name, layout in STILL_LAYOUTS.items():
                    if name in classes:
                        component = "still"
                        attributes += f' data-layout="{layout}"'
                        break
            if component:
                attributes += f' class="{component}"'
        if self.document and (classes & COMPONENTS):
            attributes += f' class="{" ".join(sorted(classes & COMPONENTS))}"'
        if tag == "table":
            self.out.append('<div class="scroll" tabindex="0" role="region" aria-label="表格">')
        if tag in {"h1", "h2"}:
            attributes += f' id="chapter-{len(self.titles)}"'
            self.titles.append("")
        self.stack.append((tag, len(self.out)))
        self.out.append(f"<{tag}{attributes}>")

    def handle_data(self, data):
        if self.meta_text is not None:
            self.meta_text.append(data)
        if not self.inside or self.skip:
            return
        if data.strip() and not self.stack:
            raise ValueError("正文外有多余文字")
        if any(tag in {"h1", "h2"} for tag, _ in self.stack):
            self.titles[-1] += data
        self.out.append(escape(data, quote=False))

    def handle_endtag(self, tag):
        if not self.inside:
            return
        if self.skip:
            self.skip -= 1
            if self.meta_text is not None and self.skip == self.meta_depth:
                self._check_source("".join(self.meta_text))
                self.meta_text = None
            return
        if tag == "main" and self.document:
            self.inside = False
            return
        if not self.stack or self.stack[-1][0] != tag:
            raise ValueError(f"标签不匹配 </{tag}>")
        _, index = self.stack.pop()
        if tag in {"h1", "h2"} and not self.titles[-1].strip():
            raise ValueError("标题不能为空")
        if tag == "p" or "data-source-" in self.out[index]:
            if not re.sub("<[^>]+>", "", "".join(self.out[index + 1:])).strip():
                raise ValueError("正文或引用内容为空")
            self.paragraphs += tag == "p"
        self.out.append(f"</{tag}>")
        if tag == "table":
            self.out.append("</div>")


_SOURCE = re.compile(r"^(?:文字稿主来源|主文字稿来源)\s*[:：]\s*(.*)$")
_SOURCE_NAMES = {"asr": "语音识别", "bilibili_ai": "B 站 AI 字幕", "subtitle_track": "平台字幕"}


def _source_notes(article, origin):
    notes = _material_notes(article.source, origin)
    if article.standard:
        notes += "章节时间表示引用材料的最早起点和最晚终点，中间可能不连续。"
    return notes


def _material_notes(source, origin):
    if origin == "音画直读":
        return "仅依据本次实际选取的原声音画片段。" + escape(getattr(source, "origin_note", ""))
    labels = []
    for line in source.header:
        match = _SOURCE.match(line.strip())
        if match and (label := _SOURCE_NAMES.get(match[1].strip().lower())):
            labels.append(f"文字稿来源：{label}。")
    if source.observations:
        labels.append("部分内容还参考了局部音画材料。")
    return "".join(labels) or "根据视频文字稿整理。"


def _attribution(source):
    lines = []
    for raw in source.header:
        line = raw.strip().removeprefix("# ")
        if not line or _SOURCE.match(line) or line.casefold() == "fixture":
            continue
        # Some evaluation inputs used a placeholder instead of an uploader.
        fields = re.split(r"[；;]", line, maxsplit=2)
        if len(fields) == 3 and fields[1].strip().casefold() == "fixture":
            line = fields[0] + "；" + fields[2]
        lines.append(line)
    if len(lines) > 1 and lines[0] in lines[1]:
        lines.pop(0)
    text = "\n".join(lines)
    urls = list(URL.finditer(text))
    if not urls:
        return escape(text)
    url = urls[-1]
    link = escape(url[0])
    return (
        escape(text[:url.start()])
        + f'<a href="{link}" target="_blank" rel="noopener noreferrer">{link}</a>'
        + escape(text[url.end():])
    )


def _source_rows(article, origin):
    source = article.source
    details = []
    if article.description.strip():
        details.append(_render_video_description(article.description, as_row=True))
    if credit := _attribution(source):
        meta = ' class="meta"' if source.original_duration is not None else ""
        details.append(f"<dt>视频来源</dt><dd{meta}>{credit}</dd>")
    details.append(f"<dt>取材说明</dt><dd>{_source_notes(article, origin)}</dd>")
    return "".join(details)


def render(article: Article, *, origin: str) -> str:
    if article.source.original_duration is not None:
        from .light import render_light

        return render_light(article)
    if article.standard:
        from .standard import render_standard

        return render_standard(article, origin=origin)
    template = Path(__file__).with_name("reader.html").read_text()
    anchors = "".join(
        f'<a href="#chapter-{index}">{escape(title)}</a>'
        for index, title in enumerate(article.titles[1:], 1)
    )
    fields = {
        "details": _source_rows(article, origin),
        "controls": Path(__file__).with_name("reader.js").read_text(),
        "title": escape(article.titles[0]),
        "article": article.html,
        "nav": f'<nav aria-label="章节"><b>目录</b>{anchors}</nav>' if anchors else "",
        "origin": escape(origin),
    }
    return re.sub(r"\{\{(\w+)\}\}", lambda match: fields[match[1]], template)
