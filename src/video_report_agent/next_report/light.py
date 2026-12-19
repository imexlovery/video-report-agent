"""Independent reading copy for the Astra original-video route."""

import math
import re
from copy import deepcopy
from html import escape, unescape
from pathlib import Path
from xml.etree import ElementTree as ET

from .render import _source_rows
from .standard import _element, _place_media, _sections, _take_intro


def _group_frames(body):
    """Reserve adjacent frame comparisons before assigning space to prose and images."""
    nodes = iter(enumerate(body))
    groups = []
    previous = None
    sides = []
    paired = False
    for index, node in nodes:
        if node.tag == "h2":
            sides.clear()
            paired = False
        if node.get("class") != "moment":
            groups.append(node)
            continue
        if node.get("data-layout") == "side":
            sides.append(node)
        if (
            not paired
            and node.get("data-layout") == "pair"
            and index + 1 < len(body)
            and body[index + 1].get("data-layout") == "pair"
            and (previous is None or previous.get("class") != "frame-pair")
        ):
            # Prefer the explicit comparison. Never shrink consecutive groups of images.
            if previous is not None and previous.get("data-layout") == "side":
                previous.set("data-layout", "compact")
            for side in sides:
                side.set("data-layout", "compact")
            pair = _element("div", "frame-pair")
            pair.extend((node, next(nodes)[1]))
            node, paired = pair, True
        previous = node
        groups.append(node)
    return groups


def _pair_stills(body):
    """Pair nearby short prose with a frame, at most once per section."""
    blocks = []
    reverse = paired_in_section = last_image_was_split = False
    for node in _group_frames(body):
        if node.tag == "h2":
            paired_in_section = False
        if node.get("class") == "frame-pair":
            paired_in_section = last_image_was_split = True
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
        "DETAILS": _source_rows(article, "音画直读"),
        "VIEWER": viewer,
    }
    page = Path(__file__).with_name("light.html").read_text()
    return re.sub(r"\{\{(\w+)\}\}", lambda match: fields[match[1]], page)
