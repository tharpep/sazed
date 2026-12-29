"""Takes links to pages that do not exist out of text and source lists, before Pryce reads them."""

import asyncio
import json
import logging
import re
from dataclasses import dataclass

import httpx

from app.config import settings
from app.http_client import get_client

logger = logging.getLogger(__name__)

AT_MOST = 200
# Never raise to 30: the worker gives up on its finish call then.
WAIT_SECONDS = 24.0

_ADDRESS = r"https?://(?:[^\s()<>|\"`\\]|\([^\s()<>|\"`\\]*\))++"
_TOKEN = re.compile(
    rf"""
      ^[ \t>]*(?:(?:[-*+]|\d{{1,9}}[.)])[ \t]+)?(?P<fence>`{{3,}}+|~{{3,}}+)[^`\n]*\n
      (?:(?![ \t>]*(?P=fence)[`~]*[ \t\r]*$).*(?:\n|\Z))*+(?:[ \t>]*(?P=fence).*)?
    | (?<!`)(?P<tick>`++)
      (?:(?!`)(?:[^\n]|\n(?![ \t]*\n))|(?!(?P=tick)(?!`))`+){{1,2000}}+(?P=tick)(?!`)
    | !?\[(?P<words>(?:[^\[\]]|\[[^\[\]]{{0,200}}\]){{0,500}}+)\]
      \([ ]?<?(?P<linked>{_ADDRESS})>?(?:[ ]+"[^"\n]{{0,300}}")?[ ]?\)
    | <(?P<angled>https?://[^\s<>]++)>
    | (?P<bare>{_ADDRESS})(?P<cut><)?
    """,
    re.MULTILINE | re.VERBOSE | re.IGNORECASE,
)
_BULLET = re.compile(r"[ \t]*[-*+][ \t]+")
_INDENT = re.compile(r"(?:[ \t\r]*\n)*+([ \t]*)(?=\S)")
_UNSAFE = str.maketrans({"(": "%28", ")": "%29", "|": "%7C", "`": "%60", "\\": "%5C"})
_PLACEHOLDER = re.compile(r"[{}\[\]…]|\.\.\.|[^\x21-\x7e]")


@dataclass(frozen=True)
class Found:
    """What the gateway found: `gone` for a page that does not exist, `real` for a new address."""

    gone: bool = False
    real: str = ""


@dataclass(frozen=True)
class _Link:
    start: int
    end: int
    address: str
    words: str | None = None


def _links(text: str) -> list[_Link]:
    """Every link in Markdown that is not code, a placeholder or cut short."""
    links = []
    for match in _TOKEN.finditer(text):
        if match["linked"]:
            links.append(_Link(match.start(), match.end(), match["linked"], match["words"]))
        elif match["angled"]:
            links.append(_Link(match.start(), match.end(), match["angled"]))
        elif match["bare"] and not match["cut"]:
            address = match["bare"].rstrip(".,;:!?'*_~")
            if not _PLACEHOLDER.search(match["bare"]):
                start = match.start()
                links.append(_Link(start, start + len(address), address))
    return [link for link in links if link.address[-3:] != "://" and len(link.address) <= 2000]


async def look_up(addresses: list[str]) -> dict[str, Found]:
    """What the gateway found for each address; nothing when it could not be asked."""
    urls = list(dict.fromkeys(addresses))[:AT_MOST]
    if not urls:
        return {}
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            resp = await get_client().post(
                f"{settings.gateway_url}/links/check",
                json={"urls": urls},
                headers={"X-API-Key": settings.gateway_api_key},
                timeout=WAIT_SECONDS,
            )
        resp.raise_for_status()
        return {
            link["url"]: Found(link["state"] == "missing", link["leads_to"])
            for link in resp.json()["links"]
        }
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
        logger.warning("Links go out unchecked", exc_info=True)
        return {}


def _without(text: str, link: _Link) -> tuple[int, int, str]:
    """The edit that takes a link out: its words stay, and a bullet that was only a link goes."""
    if link.words is not None and not re.fullmatch(_ADDRESS, link.words, re.IGNORECASE):
        words = link.words.replace(link.address, f"`{link.address}`")
        return link.start, link.end, f"[{words}]" if words.isdigit() else words
    line = text.rfind("\n", 0, link.start) + 1
    end = text.find("\n", link.end) + 1 or len(text)
    if _BULLET.fullmatch(text[line : link.start]) and not text[link.end : end].strip():
        below = _INDENT.match(text, end)
        if not below or len(below[1]) <= len(_INDENT.match(text, line)[1]):
            return line, end, ""
    return link.start, link.end, f"`{link.address}`"


def _renamed(text: str, link: _Link, real: str) -> tuple[int, int, str]:
    old = text[link.start : link.end]
    return link.start, link.end, old.replace(link.address, real.translate(_UNSAFE))


def rewrite(text: str, found: dict[str, Found]) -> tuple[str, int]:
    """The text without links to missing pages and with real addresses, and how many went."""
    edits, gone = [], set()
    for link in _links(text):
        what = found.get(link.address, Found())
        if what.gone:
            gone.add(link.address)
            edits.append(_without(text, link))
        elif what.real:
            edits.append(_renamed(text, link, what.real))
    for start, end, new in reversed(edits):
        text = text[:start] + new + text[end:]
    return text, len(gone)


def _is_json(text: str) -> bool:
    try:
        return isinstance(json.loads(text), (dict, list))
    except ValueError:
        return False


async def clean_answer(text: str) -> str:
    """The answer with its links checked, or as it came when anything goes wrong."""
    try:
        return await _checked(text)
    except Exception:
        logger.exception("An answer's links could not be checked")
        return text


async def _checked(text: str) -> str:
    """The answer without dead links, and a last line saying how many went."""
    if _is_json(text):
        return text
    text, gone = rewrite(text, await look_up([link.address for link in _links(text)]))
    if not gone:
        return text
    note = (
        "1 link was removed because its page doesn't exist."
        if gone == 1
        else f"{gone} links were removed because their pages don't exist."
    )
    return f"{text.rstrip()}\n\n_{note}_"


async def clean_sources(lists: list[list[str]]) -> list[list[str]]:
    """Each list without its missing pages, with real addresses, and without repeats."""
    lists = [[url for url in urls if re.fullmatch(r"(?i)https?://\S+", url)] for urls in lists]
    found = await look_up([url for urls in lists for url in urls if len(url) <= 2000])
    return [
        list(
            dict.fromkeys(
                found.get(url, Found()).real or url
                for url in urls
                if not found.get(url, Found()).gone
            )
        )
        for urls in lists
    ]
