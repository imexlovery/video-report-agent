"""Independent reading copy for the Astra original-video route."""

import math
import re
from copy import deepcopy
from html import escape, unescape
from pathlib import Path
from xml.etree import ElementTree as ET

from .standard import _element, _place_media, _sections, _source_details, _take_intro


def _pair_stills(body):
    """Keep the reading order intact. Only pair nearby short prose with an actual image."""
    blocks = []
    reverse = paired_in_section = last_image_was_split = False
    for node in body:
        if node.tag == "h2":
            paired_in_section = False
        if node.get("class") != "moment":
            blocks.append(node)
            continue
        side = node.get("data-layout") == "side"
        paragraphs = []
        if side and not paired_in_section and not last_image_was_split:
            length = 0
            for prev in blocks[-2:][::-1]:
                if prev.tag != "p" or prev.get("class"):
                    break
                length += len("".join(prev.itertext()))
                if length > 160:
                    break
                paragraphs.insert(0, prev)
        last_image_was_split = bool(paragraphs)
        if paragraphs:
            del blocks[-len(paragraphs):]
            pair = _element("div", "split reverse" if reverse else "split")
            ET.SubElement(pair, "div").extend(paragraphs)
            pair.append(node)
            node = pair
            paired_in_section = True
            reverse = not reverse
        elif side:
            # The frame is useful even when another narrow column would be repetitive.
            node.set("data-layout", "compact")
        blocks.append(node)
    body[:] = blocks


def render_light(article, *, public=False, allow_stills=False):
    """Use the verified original duration, never a model-supplied page or clock."""
    seconds = round(article.source.original_duration)
    minutes, sec = divmod(seconds, 60)
    hours = f"{minutes // 60:02}:" if minutes >= 60 else ""
    text = unescape(re.sub("<[^>]*>", "", article.html))
    words = re.findall(r"[a-zA-Z0-9]+|[^\s\x00-\x7f]", text)
    credit, description, notes = _source_details(article, "音画直读")
    theme = viewer = intro = ""
    if article.standard:
        body = deepcopy(article.body)
        viewer = _place_media(body, article, public=public, allow_stills=allow_stills)
        intro = '<header class="intro">' + _take_intro(body, article, light=True) + "</header>"
        _pair_stills(body)
        content = _sections(body, article.source, light=True)
        if not public:
            theme = Path(__file__).with_name("light-theme.html").read_text()
    else:
        # Brief's sanitized fragment can include wrappers. Never enable media on this path.
        content = article.html
    fields = {
        "TITLE": escape(article.titles[0]),
        "THEME": theme,
        "DURATION": f"{hours}{minutes % 60:02}:{sec:02}",
        "MINUTES": str(max(1, math.ceil(len(words) / 350))),
        "MODE": "standard" if article.standard else "brief",
        "INTRO": intro,
        "BODY": content,
        "CREDIT": credit,
        "DESCRIPTION": description,
        "NOTES": notes,
        "VIEWER": viewer,
    }
    page = Path(__file__).with_name("light.html").read_text()
    return re.sub(r"\{\{(\w+)\}\}", lambda match: fields[match[1]], page)
