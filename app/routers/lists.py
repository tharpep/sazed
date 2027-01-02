"""What the console asks of Sazed about lists: a look, a new fact and pasted words."""

import logging

import anthropic
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from app.lists import facts, model, setup
from app.notes import client, links
from app.notes.client import NotesError
from app.notes.filing import FilerError

logger = logging.getLogger(__name__)

router = APIRouter()

_MOST_FACTS = 12
_KEPT_WORDS = 20_000
_STATES = ("ok", "blocked", "missing", "not_allowed")

FACT_SYSTEM = """Pryce typed the label of a fact to compare the items of one of his lists on.

Say how that fact is kept.
- "kind": money, number, words, date or yes.
- "unit": what follows the figure, such as a measure or a period, or empty.
- "one": the unit for exactly one, when it differs, or empty.
- "no": for a yes fact, what to show when the answer is no, or empty.
- "better": low or high when one direction is plainly better, else empty.
- "event": true only for a date to go or be somewhere."""

FACT_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": setup.KIND,
        "unit": {"type": "string"},
        "one": {"type": "string"},
        "no": {"type": "string"},
        "better": setup.BETTER,
        "event": {"type": "boolean"},
    },
    "required": ["kind", "unit", "one", "no", "better", "event"],
    "additionalProperties": False,
}


class FactBody(BaseModel):
    label: str = Field(min_length=1, max_length=40)


class WordsBody(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)


async def _read() -> None:
    async with facts.reading:
        try:
            await facts.read_facts(await client.lists())
        except Exception:
            logger.warning("Lists wait for the next look", exc_info=True)


async def _list(list_id: str) -> dict:
    found = await client.lists()
    one = next((one for one in found["lists"] if one["id"] == list_id), None)
    if one is None:
        raise HTTPException(404, "No such list")
    return one


async def _link(list_id: str, item_id: str) -> dict:
    one = await _list(list_id)
    item = next((item for item in one["items"] if item["id"] == item_id), None)
    if item is None or not item.get("url"):
        raise HTTPException(404, "No such link on the list")
    return item


@router.post("/look", status_code=202)
async def look() -> dict:
    """Open the links just added to a list, then read their facts."""
    links.look_soon()
    return {"ok": True}


@router.post("/{list_id}/facts")
async def add_fact(list_id: str, body: FactBody, background: BackgroundTasks) -> dict:
    label = " ".join(body.label.split())
    key = setup.slug(label)
    if not key or key in setup.RESERVED:
        raise HTTPException(422, "That cannot be the name of a fact")
    try:
        one = await _list(list_id)
        kept = one.get("facts") or []
        if any(f["key"] == key or f["label"].casefold() == label.casefold() for f in kept):
            raise HTTPException(409, "The list already keeps that fact")
        if len(kept) >= _MOST_FACTS:
            raise HTTPException(409, f"A list keeps at most {_MOST_FACTS} facts")
        others = ", ".join(f["label"] for f in kept) or "(none)"
        content = f"List: {one.get('name') or ''}\nOther facts: {others}\nLabel: {label}"
        answer, _ = await model.ask("list_fact", FACT_SYSTEM, content, FACT_SCHEMA, 200)
        fact = setup.fact_of(label, answer)
        if fact is None:
            raise HTTPException(502, "The model's answer could not be read")
        changed = await client.list_keeps(list_id, facts=[fact])
    except NotesError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    except FilerError as exc:
        raise HTTPException(502, "The model's answer could not be read") from exc
    except anthropic.APIError as exc:
        raise HTTPException(502, "The model call failed") from exc
    background.add_task(_read)
    return changed


@router.post("/{list_id}/items/{item_id}/again")
async def try_again(list_id: str, item_id: str, background: BackgroundTasks) -> dict:
    try:
        item = await _link(list_id, item_id)
        url = item["url"]
        page = await links.opened({"url": url, "picture": not item.get("picture")})
        await client.put_link(url, page)
    except NotesError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    facts.hand(url, page)
    background.add_task(_read)
    return {"state": page["state"] if page.get("state") in _STATES else "blocked"}


@router.post("/{list_id}/items/{item_id}/words")
async def paste_words(
    list_id: str, item_id: str, body: WordsBody, background: BackgroundTasks
) -> dict:
    page = {"state": "ok", "words": body.text[:_KEPT_WORDS]}
    try:
        url = (await _link(list_id, item_id))["url"]
        await client.put_link(url, page)
    except NotesError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    facts.hand(url, page)
    background.add_task(_read)
    return {"ok": True}
