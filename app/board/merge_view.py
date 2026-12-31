"""What the merge view says about a pull request. Pure functions; PR text is data, never markup."""

import html
import re
from collections.abc import Mapping
from typing import Any

NO_CHECKS_GRACE_S = 180
LARGE_ADDITIONS = 2000
_BODY_MAX = 65_536
_LINE_MAX = 2000
_TEXT_MAX = 400
_CHANGES_MAX = 12
_TRY_MAX = 6
_BY_MAX = 40
_REVIEWERS = (
    ("review-deep", "Claude Opus"),
    ("review-light", "Claude Sonnet"),
    ("gemini", "Gemini"),
)
_AGENTS = {"agy": "Gemini", "claude": "Claude"}

_COMMENT = re.compile(r"(`[^`\n]*`)|<!--.*?(?:-->|\Z)", re.DOTALL)
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ ]+(.*))?$")
_BULLET = re.compile(r"^( *)(?:[-*+]|\d{1,9}[.)])(?:[ ]+(.*))?$")
_RULE = re.compile(r"^ *([-*_])(?: *\1){2,} *$")
_PROTECTED = re.compile(r"^ *(?:[-*] +)?\**Kind\**[ ]*:[ ]*\**[ ]*protected\b", re.IGNORECASE)

_LEAD = re.compile(r"^\s*(?:>\s*)*(?:\[[ xX]\](?:\s+|$))?")
_LITERAL = re.compile(r"\\([\\`*_{}\[\]()#+\-.!<>~|])|(`+)(.+?)\2")
_AUTOLINK = re.compile(r"<((?:https?|mailto):[^<>\s]*)>")
_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_TAG = re.compile(r"</?[A-Za-z][^<>]*>")
_LINK = re.compile(r"!?\[([^\[\]]*)\](?:\((?:[^()]|\([^()]*\))*\)|\[[^\[\]]*\])")
_EMPHASIS = (
    re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*"),
    re.compile(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)"),
    re.compile(r"~~(?=\S)(.+?)(?<=\S)~~"),
    re.compile(r"(?<![\w*])\*(?=[^\s*])([^*]+?)(?<=\S)\*(?![\w*])"),
    re.compile(r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)"),
)
_KEPT = re.compile("\x00(\\d+)\x00")

Lines = list[tuple[str, bool]]


def _lines(body: Any) -> Lines:
    """The body's lines, each saying whether it is inside a code fence."""
    if not isinstance(body, str):
        return []
    text = body[:_BODY_MAX].replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    text = _COMMENT.sub(lambda m: m[1] or "", text)
    out: Lines = []
    fence = None
    for raw in text.split("\n"):
        line = raw[:_LINE_MAX].expandtabs(4).rstrip()
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = None
            else:
                out.append((line, True))
        elif mark and not (mark[1][0] == "`" and "`" in mark[2]):
            fence = mark[1]
        else:
            out.append((line, False))
    return out


def _section(lines: Lines, name: str) -> Lines | None:
    found: Lines | None = None
    for line, code in lines:
        heading = None if code else _HEADING.match(line)
        if heading and len(heading[1]) <= 2:
            if found is not None:
                return found
            title = (heading[2] or "").strip(" #:*_").lower()
            if len(heading[1]) == 2 and title == name:
                found = []
        elif found is not None:
            found.append((line, code))
    return found


def _bullet(line: str) -> re.Match[str] | None:
    return None if _RULE.match(line) else _BULLET.match(line)


def _ends_item(line: str) -> bool:
    return bool(
        not line.strip()
        or _HEADING.match(line)
        or _RULE.match(line)
        or line.lstrip().startswith("|")
    )


def _bullets(lines: Lines) -> list[str]:
    """The top-level bullets, wrapped lines joined and sub-bullets dropped."""
    marks = [m for line, code in lines if not code and (m := _bullet(line))]
    top = min((len(m[1]) for m in marks), default=0)
    found: list[list[str]] = []
    inside = False
    for line, code in lines:
        if code:
            inside = False
        elif mark := _bullet(line):
            inside = len(mark[1]) < top + 2
            if inside:
                found.append([mark[2] or ""])
        elif _ends_item(line):
            inside = False
        elif inside:
            found[-1].append(line.strip())
    return [" ".join(parts) for parts in found]


def _paragraph(lines: Lines) -> str:
    found: list[str] = []
    for line, code in lines:
        if code or not line.strip() or _HEADING.match(line) or _RULE.match(line):
            if found:
                break
            continue
        mark = _BULLET.match(line)
        found.append((mark[2] or "") if mark else line.strip())
    return " ".join(found)


def _plain(text: str) -> str:
    """Markdown as the words it shows."""
    kept: list[str] = []

    def keep(match: re.Match[str]) -> str:
        kept.append(match[1] if match[1] is not None else match[3].strip())
        return f"\x00{len(kept) - 1}\x00"

    text = _LITERAL.sub(keep, _LEAD.sub("", text[:_LINE_MAX]))
    text = _TAG.sub("", _BREAK.sub(" ", _AUTOLINK.sub(r"\1", text)))
    text = _LINK.sub(r"\1", _LINK.sub(r"\1", text))
    for pattern in _EMPHASIS:
        text = pattern.sub(r"\1", text)
    text = _KEPT.sub(lambda m: kept[int(m[1])], html.unescape(text))
    return " ".join(text.split())[:_TEXT_MAX].rstrip()


def changes(body: Any) -> list[str]:
    """The `## Summary` bullets, else the first paragraph as one."""
    lines = _lines(body)
    summary = _section(lines, "summary")
    if summary is None:
        found = [_paragraph(lines)]
    else:
        found = _bullets(summary) or [_paragraph(summary)]
    return [text for text in map(_plain, found) if text][:_CHANGES_MAX]


def try_it(body: Any) -> list[str]:
    """The bullets, or else the lines, under `## Test plan`."""
    plan = _section(_lines(body), "test plan") or []
    found = [_plain(text) for text in _bullets(plan)]
    if not found:
        found = [
            line.strip()[:_TEXT_MAX] if code else _plain(line)
            for line, code in plan
            if code or not _HEADING.match(line)
        ]
    return [text for text in found if text][:_TRY_MAX]


def is_protected(body: Any) -> bool:
    return any(not code and _PROTECTED.match(line) for line, code in _lines(body))


def reviewer(source: Any) -> str:
    """A review's source as the name Pryce reads."""
    head = str(source or "").split(",")[0].strip()
    for mark, name in _REVIEWERS:
        if mark in head.lower():
            return name
    return _AGENTS.get(head.lower(), head[:_BY_MAX].rstrip())


def check_state(facts: Mapping[str, Any]) -> str | None:
    """The checks' state; none on a pull request just opened reads as running."""
    state = (facts.get("checks") or {}).get("state")
    age = facts.get("age_s")
    if state == "none" and age is not None and age < NO_CHECKS_GRACE_S:
        return "running"
    return state


def _verdict(facts: Mapping[str, Any]) -> str | None:
    return (facts.get("review") or {}).get("verdict")


def warnings(facts: Mapping[str, Any]) -> list[str]:
    """The warning codes, in the order they are shown."""
    checks = check_state(facts)
    undo = bool(facts.get("undoes"))
    found = {
        "not_live": facts.get("not_live"),
        "failing": checks == "failing",
        "changes_requested": _verdict(facts) == "request_changes",
        "conflict": facts.get("mergeable") is False,
        "refused": facts.get("refused"),
        "protected": facts.get("protected"),
        "unreviewed": not facts.get("review") and not undo,
        "no_checks": checks == "none",
        "large": (facts.get("additions") or 0) >= LARGE_ADDITIONS,
        "undo": undo,
    }
    return [code for code, holds in found.items() if holds]


def blocked(facts: Mapping[str, Any]) -> str | None:
    """Why the pull request cannot merge now; a merged one has nothing left to block."""
    state = facts.get("state")
    if state in ("draft", "closed"):
        return state
    if state == "merged":
        return None
    if facts.get("sending"):
        return "sending"
    checks = check_state(facts)
    if checks in ("failing", "running"):
        return checks
    if _verdict(facts) == "request_changes":
        return "changes_requested"
    return "conflict" if facts.get("mergeable") is False else None
