"""The one sentence that says what a card is, taken from the start of its text."""

import re

MAX_CHARS = 160
OPENING_CHARS = 1000

_FENCE = re.compile(r"^(```|~~~).*?(?:^\1|\Z)", re.DOTALL | re.MULTILINE)
_SKIPPED = re.compile(r"#+\s.*|\*\*[^*]+\*\*:?|[-*_\s]{3,}")
_MARKER = re.compile(r"^(?:[-*+>]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_LABEL = re.compile(r"^\*\*[^*]{1,40}(?::\*\*|\*\*:)\s*")
_LINK = re.compile(r"\[([^\]]+)\]\([^)\s]+\)")
_BOLD = re.compile(r"\*\*(\S(?:[^*]*\S)?)\*\*")
_END = re.compile(r"(?<!e\.g)(?<!i\.e)(?<!\bvs)[.!?][\"')]?(?=\s+[\"'(]?[A-Z0-9])")


def _first_paragraph(text: str) -> str:
    """The first line that says something, with the lines it wraps onto."""
    kept: list[str] = []
    for line in map(str.strip, _FENCE.sub("", text).splitlines()):
        if kept and (not line or _MARKER.match(line) or _SKIPPED.fullmatch(line)):
            break
        if line and not _SKIPPED.fullmatch(line):
            kept.append(line)
    return " ".join(kept)


def about(text: str | None) -> str | None:
    """The first sentence of a card's text without its Markdown, or None when it has none."""
    line = _LABEL.sub("", _MARKER.sub("", _first_paragraph(text or "")))
    line = _BOLD.sub(r"\1", _LINK.sub(r"\1", line)).replace("`", "")
    line = _MARKER.sub("", line).strip(" :")
    if end := _END.search(line):
        line = line[: end.end()]
    if len(line) > MAX_CHARS:
        line = line[: MAX_CHARS - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return line[:1].upper() + line[1:] or None
