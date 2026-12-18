"""The Next author provides relations. Only trusted code supplies the Standard layout."""

import math
import re
import unicodedata
from copy import deepcopy
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit
from xml.etree import ElementTree as ET

from ..report_content import _render_video_description
from .render import URL, _attribution, _source_notes

COMPONENTS = {
    "dl": (
        "definitions",
        "evidence",
        "viewpoints",
        "comparison",
        "metrics",
        "percent",
        "mapping",
        "tiles",
    ),
    "p": ("callout", "keyline", "diagram", "still"),
    "ul": ("branches",),
    "ol": ("route", "steps"),
}


def component_for(tag, classes):
    return next((item for item in COMPONENTS.get(tag, ()) if item in classes), "")


def parse_body(fragment):
    """Only parse the escaped, allowlisted output of Article, never raw provider markup."""
    xml = re.sub(r"<(br|col)(\s[^<>]*)?>", r"<\1\2/>", fragment)
    try:
        body = ET.fromstring("<root>" + xml + "</root>")
    except ET.ParseError:
        raise ValueError("正文含无效字符或未配对标签") from None
    if body[0].tag != "h1" or len(body.findall("h2")) != len(body.findall(".//h2")):
        raise ValueError("h1 和 h2 直接放在正文顶层，无需外壳")
    diagrams = list(body.iterfind(".//p[@class='diagram']"))
    if len(diagrams) > 1:
        raise ValueError("一篇最多一幅图，请选择最值得画的关系")
    for item in diagrams:
        if item not in body or not item.get("data-source-units") or len(item):
            raise ValueError("图示用顶层 p，绑定来源单元，只写一句纯文字说明")
        if len(item.text or "") > 200:
            raise ValueError("图示说明请收窄到 200 字以内的一个关系")
    for group in body.iter("dl"):
        if not group.get("class"):
            continue
        if not len(group) or (group.text or "").strip():
            raise ValueError("dl 需要一个或多个分组项")
        for item in group:
            if (
                item.tag != "div"
                or [child.tag for child in item] != ["dt", "dd"]
                or (item.text or "").strip()
                or (item.tail or "").strip()
                or any((c.tail or "").strip() or not "".join(c.itertext()).strip() for c in item)
            ):
                raise ValueError("dl 每项用 div 包含一个非空 dt 和 dd，来源放 div 上")
    return body


def review_notes(article):
    """Suggest passages for rereading, never infer semantic omissions from a time gap."""
    referenced = {uid for group in article.references for uid in group}
    gaps = []
    pending = []

    def finish():
        if not pending:
            return
        first, last = pending[0], pending[-1]
        length = last["end_ms"] - first["start_ms"]
        gaps.append((length, first, pending[len(pending) // 2], last))
        pending.clear()

    for unit in article.source.units.values():
        if unit["id"] in referenced:
            finish()
        else:
            pending.append(unit)
    finish()
    lines = [
        "从原文反查草稿，优先补足缺失的独立问题、解释和改变结论的条件。"
        "优先用 edit 或 revise 局部补缺，避免全篇重写和丢失原有条件。"
        "保留原有信息。无需修改时可提交当前稿。"
    ]
    if gaps:
        lines.append(
            "以下连续片段没有直接引用，按跨度列出。回查是否漏掉独立观点、条件或反例；"
            "无关材料跳过，不能靠多填编号补内容。"
        )
        for length, first, middle, last in sorted(gaps, key=lambda g: -g[0])[:6]:
            lines.append(
                f"{first['id']}–{last['id']}（约{length // 1000}秒）"
                f"{first['text'][:50]} … {middle['text'][:50]} … {last['text'][:50]}"
            )
    # The ending can resolve an earlier question even if it already has citations.
    units = list(article.source.units.values())
    if len(units) > 24:
        lines.append("回看收尾，区分新判断、回应和寒暄。编号只用于定位。")
        lines.extend(f"{u['id']} {u['text'][:64]}" for u in units[-16:])
    return "\n".join([*lines, *layout_notes(article)])


def _dense_regions(article):
    """Locate likely walls of prose on a 768 px Standard page at 17 px per em."""
    found = []
    count = lines = 0
    start = ""
    for index, node in enumerate([*article.body, None]):
        text = ""
        if node is not None and node.tag == "p" and not node.get("class"):
            text = "".join(node.itertext()).strip()
        # Estimate line wraps, not a word budget. A run ends at a short passage or component.
        width = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)
        height = (width + 89) // 90
        if height >= 3:
            if not count:
                start = text[:20]
            count += 1
            lines += height
        else:
            if count >= 3 and lines >= 12:
                found.append((index - count, index, f"「{start}…」起连续 {count} 段"))
            count = lines = 0
    return found


def dense_passages(article):
    return [label for _, _, label in _dense_regions(article)]


def validate_layout_edit(original, revised, *, headings_only=False):
    """Compare parsed blocks, so a line edit cannot replace neighboring content."""
    regions = _dense_regions(original)

    def blocks(article):
        return [ET.tostring(node, encoding="unicode").rstrip() for node in article.body]

    changes = SequenceMatcher(None, blocks(original), blocks(revised), autojunk=False)
    for action, start, end, a, b in changes.get_opcodes():
        if action == "equal":
            continue
        if not any(left <= start <= end <= right for left, right, _ in regions):
            raise ValueError("排版复核改动了提示范围以外的正文")
        if headings_only and (
            action != "insert" or b != a + 1 or revised.body[a].tag != "h3"
            or len(revised.body[a]) or not (revised.body[a].text or "").strip()
            or not any(left < start < right for left, right, _ in regions)
        ):
            raise ValueError("转写长段仅可在段间插入纯文字小标题")
        for block in revised.body[a:b]:
            if block.tag in ("h1", "h2") or block.get("class") in ("diagram", "still"):
                raise ValueError("排版复核不能增加章节或媒体")
    before = {u for ref in original.references for u in ref}
    after = {u for ref in revised.references for u in ref}
    if not before <= after:
        raise ValueError("排版复核丢失原有来源")


def layout_notes(article):
    """Layout feedback is meaningful even when the source contains no transcript."""
    light = article.source.original_duration is not None
    lines = []
    # Flag runs for a human or the same writer to inspect. Short prose is still legitimate.
    prose = []
    for node in article.body:
        if node.tag == "p" and not node.get("class"):
            prose.append("".join(node.itertext()).strip())
            if len(prose) == 3:
                lines.append(
                    f"从「{prose[0][:22]}」起有连续正文。短叙事可以保留，"
                    + ("合并重复铺垫，保留改变判断的细节。" if light else
                       "如为密集说明，请只改这一处，让映射、路线或对照直接承载信息。")
                )
        elif node.tag not in ("h3", "h4"):
            prose.clear()
    crowded = []
    for item in article.body.iter():
        if item.tag not in ("dd", "td", "li") and item.get("class") not in ("callout", "keyline"):
            continue
        text = "".join(item.itertext()).strip()
        if len(text) > 90:
            crowded.append((len(text), text[:22]))
    if crowded:
        lines.append("以下组件单项可能过密。将展开说明移至相邻通栏正文，不删信息。")
        lines.extend(f"{n} 字 · {title}…" for n, title in sorted(crowded, reverse=True)[:6])
    if not light and not any(
        n.tag in ("table", "dl", "ol", "ul") or n.get("class") in ("callout", "keyline")
        for n in article.body.iter()
    ):
        lines.append(
            "当前主要是段落。若有同组分类、对照、操作或分歧，考虑直接用组件呈现；"
            "叙事与连续论证可保留段落。"
        )
    return lines


def _element(tag, css):
    return ET.Element(tag, {"class": css})


def _html(node):
    return ET.tostring(node, encoding="unicode", method="html")


def _format_group(group):
    """Preserve item order, text and bindings. Never split a group to fill a grid."""
    kind = group.get("class")
    if not kind:
        return
    if kind == "viewpoints":
        if len(group) == 1:
            group.tag = "div"
            group.set("class", "callout")
            group[0][0].tag = "h3"
            group[0][1].tag = "div"
        return
    if kind == "definitions":
        # Long entries need the full reading width. Keep the entire set together.
        if max(len("".join(item[1].itertext())) for item in group) > 180:
            group.set("class", "categories categories-detailed")
            for i, item in enumerate(group):
                item.set("class", "category")
                item.set("data-tone", ("rust", "plum", "ochre")[i % 3])
        return
    if kind == "tiles":
        group.set("class", "categories categories-balanced")
        for item in group:
            item.set("class", "category")
        return
    if kind == "mapping":
        for item in group:
            item.set("class", "mapping-row")
            item[0].set("class", "mapping-task")
            item[1].set("class", "mapping-relation")
        return
    if kind == "percent":
        values = ["".join(item[1].itertext()).strip() for item in group]
        if any(len(item[1]) for item in group) or not all(
            re.fullmatch(r"(?:100(?:\.0+)?|[0-9]{1,2}(?:\.[0-9]+)?)[%％]", v) for v in values
        ):
            group.set("class", "definitions")
            return
        for item, value in zip(group, values, strict=True):
            ET.SubElement(
                item[1],
                "meter",
                min="0",
                max="100",
                value=value[:-1],
                attrib={"aria-hidden": "true"},
            )
        return
    if kind == "metrics":
        if any(len("".join(item[1].itertext()).strip()) > 22 for item in group):
            group.set("class", "definitions")
            return
        group.set("class", "stats")
        for item in group:
            item.set("class", "stat")
            item[0].set("class", "caption")
            item[1].set("class", "value")
        return
    if kind == "comparison":
        group.tag = "div"
        for item in group:
            item[0].tag = "h3"
            item[1].tag = "div"
        return
    if kind == "evidence":
        group.tag = "ol"
        # A long argument loses too many lines in the two-column variant.
        full = any(len("".join(item[1].itertext())) > 120 for item in group)
        group.set("class", "evidence-rows evidence-full" if full else "evidence-rows")
        for item in group:
            item.tag = "li"
            title, detail = item
            title.tag = "h3"
            cap = _element("div", "evidence-topic")
            cap.append(title)
            detail.tag = "div"
            detail.set("class", "evidence-body")
            item[:] = [cap, detail]


def _time_url(source, seconds, *, pause=False):
    urls = URL.findall("\n".join(source.header))
    if not urls:
        return None
    try:
        parts = urlsplit(urls[-1])
        host = parts.hostname or ""
        query = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return None
    if parts.username is not None or parts.scheme not in ("http", "https"):
        return None
    bili = host == "bilibili.com" or host.endswith(".bilibili.com")
    if not bili and not any(
        host == d or host.endswith("." + d) for d in ("youtube.com", "youtu.be")
    ):
        return None
    if pause and bili and (match := re.fullmatch(r"/video/(BV[0-9A-Za-z]{10})/?", parts.path)):
        page = dict(query).get("p", "1")
        params = {"bvid": match[1], "t": seconds, "autoplay": 0, "poster": 0, "danmaku": 0}
        if re.fullmatch(r"[1-9][0-9]*", page):
            params["p"] = page
        return "https://player.bilibili.com/player.html?" + urlencode(params)
    pairs = [(k, v) for k, v in query if k not in ("t", "start", "time_continue")]
    pairs.append(("t", str(seconds) if bili else f"{seconds}s"))
    return parts._replace(query=urlencode(pairs)).geturl()


def _stamp(nodes, source):
    unit_ids = {
        u for node in nodes for el in node.iter() for u in el.get("data-source-units", "").split()
    }
    if not unit_ids:
        return ""
    first = min(source.units[u]["start_ms"] for u in unit_ids) // 1000
    last = (max(source.units[u]["end_ms"] for u in unit_ids) + 999) // 1000
    hours = any(unit["end_ms"] >= 3600000 for unit in source.units.values())

    def clock(seconds):
        prefix = f"{seconds // 3600:02}:" if hours else ""
        return f"{prefix}{seconds // 60 % 60:02}:{seconds % 60:02}"

    label = f"{clock(first)}–{clock(last)}"
    link = _time_url(source, first)
    if link:
        label = f'<a href="{escape(link)}" target="_blank" rel="noopener noreferrer">{label}</a>'
    return f'<span class="section-time">{label}</span>'


def _sections(body, source, *, light=False):
    groups, preamble = [], []
    for el in body:
        if el.tag == "h2":
            groups.append((el, []))
        elif groups:
            groups[-1][1].append(el)
        else:
            preamble.append(el)
    nav, sections = [], list(map(_html, preamble))
    for index, (heading, children) in enumerate(groups, 1):
        label = escape("".join(heading.itertext()).strip())
        num = ""
        if len(groups) > 1 and not light:
            nav.append(f'<a href="#s{index}">{label}</a>')
            num = f'<span class="num">{index}</span>'
        sections.append(
            f'<section id="s{index}"><h2>{num}<span class="section-title">{label}</span>'
            + _stamp(children, source)
            + "</h2>"
            + "".join(map(_html, children))
            + "</section>"
        )
    if nav:
        sections.insert(
            0,
            '<nav class="report-nav" aria-label="章节导航">'
            '<span class="report-nav-title">目录</span>' + "".join(nav) + "</nav>",
        )
    return "".join(sections)


def _place_diagram(body, article):
    item = body.find("p[@class='diagram']")
    if item is None:
        return
    item.attrib.pop("class")
    if not article.diagram_url:
        return
    box = _element("figure", "report-figure")
    box.attrib.update(item.attrib)
    item.attrib.clear()
    item.tag = "figcaption"
    box.set("data-report-diagram", "true")
    ET.SubElement(
        box, "img", src=article.diagram_url, alt=item.text, attrib={"class": "next-diagram"}
    )
    item.set("class", "caption")
    box.append(item)
    body[list(body).index(item)] = box


def _place_stills(body, article, public):
    placed = set()
    for item in body.iterfind(".//p[@class='still']"):
        item.attrib.pop("class")
        uid = item.get("data-source-units", "")
        if public or item not in body or uid not in article.stills or uid in placed:
            item.attrib.pop("data-layout", None)
            continue
        placed.add(uid)
        pts, jpeg = article.stills[uid]
        minutes, sec = divmod(int(pts), 60)
        stamp = f"{minutes:02}:{sec:02}"
        if minutes >= 60:
            stamp = f"{minutes // 60:02}:{minutes % 60:02}:{sec:02}"
        wrapper = _element("div", "moment")
        wrapper.attrib.update(item.attrib)
        alt = "".join(item.itertext()).strip()
        ET.SubElement(
            wrapper,
            "img",
            src="data:image/jpeg;base64," + jpeg,
            attrib={"class": "still-image", "alt": f"{stamp} {alt}"},
        )
        line = _element("p", "still-caption")
        time_node = ET.SubElement(line, "span", attrib={"class": "still-time"})
        if link := _time_url(article.source, int(pts), pause=True):
            time_node = ET.SubElement(
                time_node, "a", href=link, target="_blank", rel="noopener noreferrer",
                title="在新标签页查看原片 " + stamp,
            )
        time_node.text = stamp
        item.tag = "span"
        item.attrib.clear()
        line.append(item)
        wrapper.append(line)
        body[list(body).index(item)] = wrapper
    return bool(placed)


def render_review_player(report, size, duration):
    """Add local-only review controls to a trusted Standard render, never the public export."""
    import math

    if type(size) is not int or size <= 0 or not math.isfinite(duration) or duration <= 0:
        raise ValueError("核对页需要有效的原片大小和时长")
    css = Path(__file__).with_name("review_player.css").read_text()
    controls = Path(__file__).with_name("review_player.html").read_text()
    controls = controls.replace("{{BYTES}}", str(size)).replace("{{SECONDS}}", str(float(duration)))
    policy = (
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        "script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
        "media-src blob:; connect-src 'none'; base-uri 'none'; form-action 'none'\">"
    )
    if any(tag not in report for tag in ("<head>", "</head>", "<body>")):
        raise ValueError("缺少 Standard 核对页插入位置")
    return (
        report.replace("<head>", "<head>" + policy, 1)
        .replace("</head>", f"<style>{css}</style></head>", 1)
        .replace("<title>", "<title>原片核对 · ", 1)
        .replace("<body>", "<body>" + controls, 1)
    )


def _pair_stills(body):
    """Keep the reading order intact. Only pair nearby short prose with an actual image."""
    blocks = []
    reverse = False
    for node in body:
        if node.get("data-layout") == "side":
            paragraphs = []
            length = 0
            for prev in blocks[-2:][::-1]:
                if prev.tag != "p" or prev.get("class"):
                    break
                length += len("".join(prev.itertext()))
                if length > 160:
                    break
                paragraphs.insert(0, prev)
            if paragraphs:
                del blocks[-len(paragraphs):]
                pair = _element("div", "split reverse" if reverse else "split")
                ET.SubElement(pair, "div").extend(paragraphs)
                pair.append(node)
                node = pair
                reverse = not reverse
        blocks.append(node)
    body[:] = blocks


def _light_header(article, template, public):
    seconds = round(article.source.original_duration)
    minutes, sec = divmod(seconds, 60)
    hours = f"{minutes // 60:02}:" if minutes >= 60 else ""
    words = re.findall(r"[a-zA-Z0-9]+|[^\s\x00-\x7f]", "".join(article.body.itertext()))
    theme = ""
    if not public:
        # Share the standalone theme preference script with Standard.
        theme = template.partition("</title>")[2].partition("<style>")[0]
    return {
        "TITLE": escape(article.titles[0]),
        "THEME": theme,
        "DURATION": f"{hours}{minutes % 60:02}:{sec:02}",
        "MINUTES": str(max(1, math.ceil(len(words) / 350))),
    }


def render_standard(article, *, origin="精读", public=False, allow_stills=False):
    """Assemble the trusted template without passing its scripts or styles to the model."""
    template = (
        Path(__file__).parents[1] / "skills/video-report/assets/report-template.html"
    ).read_text()
    light = origin == "音画直读" and article.source.original_duration is not None
    viewer = ""
    if not public and article.diagram_url:
        viewer = Path(__file__).with_name("zoom.html").read_text()
    body = deepcopy(article.body)
    for parent in list(body.iter()):
        for pos, child in enumerate(parent):
            if child.tag == "ol" and child.get("class") == "route":
                child.set("class", "steps steps-route")
            if child.tag == "ul" and child.get("class") == "branches":
                wrapper = _element("div", child.attrib.pop("class"))
                wrapper.append(child)
                parent[pos] = wrapper
    for group in list(body.iter("dl")):
        _format_group(group)
    _place_diagram(body, article)
    if _place_stills(body, article, public and not (allow_stills and origin == "音画直读")):
        viewer += Path(__file__).with_name("stills.html").read_text()
        if not public:
            controls = Path(__file__).with_name("stills.js").read_text()
            viewer += f"<script>\n{controls}\nbindStillGallery(document);\n</script>"

    title = body[0]
    body.remove(title)
    if light and len(article.titles[0]) > 20:
        title.set("class", "long-title")
    intro = _html(title)
    if len(body) and body[0].tag == "p" and not body[0].get("class"):
        lead = body[0]
        body.remove(lead)
        lead.set("class", "lead")
        intro += _html(lead)
    credit = _attribution(article.source)
    if credit:
        credit = f'<p class="meta">{credit}</p>'
    notes = _source_notes(article.source, origin)
    description = (
        _render_video_description(article.description) if article.description.strip() else ""
    )
    notes += "章节时间表示引用材料的最早起点和最晚终点，中间可能不连续。"
    if light:
        _pair_stills(body)
        fields = _light_header(article, template, public)
        fields.update(
            INTRO=intro, BODY=_sections(body, article.source, light=True),
            CREDIT=credit, DESCRIPTION=description, NOTES=notes, VIEWER=viewer,
        )
        page = Path(__file__).with_name("light.html").read_text()
        return re.sub(r"\{\{(\w+)\}\}", lambda match: fields[match[1]], page)
    before, marker, rest = template.partition('<header class="intro">')
    _, footer, after = rest.partition("<footer>")
    if not marker or not footer or "{{BODY}}" not in rest:
        raise ValueError("Standard 模板缺少题头、正文或页脚")
    before = before.replace("width=900", "width=device-width,initial-scale=1")
    before = before.replace(
        '<meta charset="utf-8">',
        '<meta charset="utf-8"><meta name="referrer" content="no-referrer">',
    )
    css = Path(__file__).with_name("standard.css").read_text()
    if public:
        # Public exports must contain neither the transcript nor executable script.
        before = re.sub(r"<script>.*?</script>", "", before, flags=re.S)
        after = re.sub(r"<script>.*?</script>", "", after, flags=re.S)
    before = before.replace("</style>", css + "</style>").replace(
        "{{TITLE}}", escape(article.titles[0])
    )
    return (
        before
        + marker
        + intro
        + credit
        + "</header>"
        + description
        + _sections(body, article.source)
        + "<details><summary>来源说明</summary>"
        + notes
        + "</details>"
        + footer
        + after.replace("</body>", viewer + "</body>")
    )
