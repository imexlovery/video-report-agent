"""Optional editorial guidance for the same author's next original-video turn."""

import json
from pathlib import Path

HEADING_RULE = (
    "各级标题以短语或陈述句为主，点明对象、动作或变化。连读标题、导语和段首，"
    "别用设问串场，省去问号的“为何、如何”也算。保留原题和确实值得追问的核心疑问。"
)
NO_SELECTION = object()
GUIDES = {
    "逐项": "items.txt",
    "实操": "procedure.txt",
    "推导": "mechanism.txt",
    "对照": "comparison.txt",
    "讨论": "discussion.txt",
    "叙事": "narrative.txt",
}
MENU = "按材料关系选读一至两份细则（" + "、".join(GUIDES) + "）"


def split_note(note):
    """Earlier upload parts normally return plain notes. Only parse an explicit opt-in."""
    header, _, body = note.partition("\n")
    if header.startswith("{"):
        try:
            data = json.loads(header)
        except (ValueError, RecursionError):
            return note, NO_SELECTION
        if isinstance(data, dict) and data.get("action") == "bookmark":
            selection = data["guides"] if set(data) == {"action", "guides"} else NO_SELECTION
            return body.strip(), selection
    return note, NO_SELECTION


def read_guides(selection, row):
    # Reject only the optional selection. Keep verified notes and drafts usable.
    if not (
        isinstance(selection, list)
        and 1 <= len(selection) <= 2
        and all(isinstance(key, str) and key in GUIDES for key in selection)
    ):
        row["guides_ignored"] = True
        return ""
    row["guides"] = list(dict.fromkeys(selection))
    root = Path(__file__).with_name("guides")
    return "\n".join((root / GUIDES[key]).read_text().strip() for key in row["guides"])
