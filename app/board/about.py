"""The one sentence that says what a card is, taken from the start of its text."""

import re

MAX_CHARS = 160
OPENING_CHARS = 1000

_HEADING = re.compile(r"#+\s.*|\*\*[^*]+\*\*:?")
_MARKER = re.compile(r"^(?:[-*+>]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_LABEL = re.compile(r"^\*\*[^*]{1,40}(?::\*\*|\*\*:)\s*")
_LINK = re.compile(r"\[([^\]]+)\]\([^)\s]+\)")
_END = re.compile(r"[.!?][\"')]?(?=\s+[\"'(]?[A-Z0-9])")


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = _MARKER.sub("", line.strip(), count=1)
        if line and not _HEADING.fullmatch(line):
            return line
    return ""


def about(text: str | None) -> str | None:
    """The first sentence of a card's text without its Markdown, or None when it has none."""
    line = _LABEL.sub("", _first_line(text or ""), count=1)
    line = _LINK.sub(r"\1", line).replace("**", "").replace("`", "").strip(" :")
    if end := _END.search(line):
        line = line[: end.end()]
    if len(line) > MAX_CHARS:
        line = line[: MAX_CHARS - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return line[:1].upper() + line[1:] or None
