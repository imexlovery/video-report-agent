"""Lossless normalization of unambiguous inline citation wrappers."""

import re

# Only accept an empty, sole citation span immediately before its parent's end.
WRAPPER = re.compile(
    r"<(p|li)>((?:(?!</?(?:p|li|span)\b).)*?)"
    r'<span data-source-units="(unit-[0-9]+(?: +unit-[0-9]+)*)"></span></\1>',
    re.S,
)
BINDING = re.compile(r'(<(?:p|li|tr) data-source-units=")(unit-[0-9]+(?: +unit-[0-9]+)*)(">)')


def normalize(draft, source):
    ids = {}
    for uid in source.units:
        n = uid[5:].lstrip("0") or "0"
        ids[n] = uid if n not in ids else None

    def bind(match):
        def mapped(uid):
            if uid in source.units:
                return uid
            return ids.get(uid[5:].lstrip("0") or "0") or uid

        return match[1] + " ".join(mapped(i) for i in match[2].split()) + match[3]

    # Some writers insert a zero-width space after '<'. Only mend exact emphasis
    # tags, never normalize arbitrary markup, attributes, or source text.
    draft = re.sub(r"<\u200b+(/?strong)>", r"<\1>", draft)
    draft = WRAPPER.sub(r'<\1 data-source-units="\3">\2</\1>', draft)
    return BINDING.sub(bind, draft)
