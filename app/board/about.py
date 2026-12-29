"""The one sentence that says what a card is, taken from the start of its text."""

import re

MAX_CHARS = 160
OPENING_CHARS = 1000

_FENCE = re.compile(r"^(```|~~~).*?(?:^\1|\Z)", re.DOTALL | re.MULTILINE)
_SKIPPED = re.compile(r"#+\s.*|\*\*[^*]+\*\*:?|[-*_\s]{3,}")
_QUOTE = re.compile(r"^>[ \t]?", re.MULTILINE)
_MARKER = re.compile(r"^(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_LABEL = re.compile(r"^\*\*[^*]{1,40}(?::\*\*|\*\*:)\s*")
_LINK = re.compile(r"\[([^\]]+)\]\([^)\s]+\)")
_CODE_OR_BOLD = re.compile(r"`([^`]*)`|\*\*(\S(?:[^*]*\S)?)\*\*")
_END = re.compile(r"(?<!e\.g)(?<!i\.e)(?<!\bvs)[.!?][\"')]?(?=\s+[\"'(]?[A-Z0-9])")


def _first_paragraph(text: str) -> str:
    """The first line that says something, with the lines it wraps onto."""
    kept: list[str] = []
    for line in map(str.strip, _QUOTE.sub("", _FENCE.sub("", text)).splitlines()):
        bare = _MARKER.sub("", line)
        skipped = not bare or _SKIPPED.fullmatch(bare)
        if kept and (skipped or bare != line or _LABEL.match(line)):
            break
        if not skipped:
            kept.append(bare)
    return " ".join(kept)


def about(text: str | None) -> str | None:
    """The first sentence of a card's text without its Markdown, or None when it has none."""
    line = _LINK.sub(r"\1", _LABEL.sub("", _first_paragraph(text or "")))
    line = _CODE_OR_BOLD.sub(lambda m: m[1] or m[2] or "", line).replace("`", "")
    line = _MARKER.sub("", line).strip(" :")
    if end := _END.search(line):
        line = line[: end.end()]
    if len(line) > MAX_CHARS:
        line = line[: MAX_CHARS - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return line[:1].upper() + line[1:] or None
