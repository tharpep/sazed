"""Filing real notes: one captured note, and the sweep over the inbox."""

import asyncio
import json
import logging
import re
from dataclasses import replace

import anthropic

from app.agent.context import FILER, FILING_TOOL, PUT_TOOL
from app.agent.tools import execute_tool
from app.config import settings
from app.lists import placing
from app.lists.model import is_down
from app.notes.client import NotesError, list_notes, read_note, topics
from app.notes.filer import file_text, tag_topic
from app.notes.filing import FILER_VERSION, FilerError, FilerUsage, Filing, NothingToFile
from app.notes.projects import project_topics
from app.policy import snapshot
from app.record import store as record_store

logger = logging.getLogger(__name__)

INBOX = "inbox"
_GATEWAY_ERROR = re.compile(r"Error (\d{3}): (.*)", re.DOTALL)
_TRANSPORT_ERROR = re.compile(r"Request timed out\.|Request error: .*", re.DOTALL)


TEXT_TRIES_AFTER_IMAGES = 2

# Notes whose images the model could not read: path -> (note version, failed text-only calls).
# In process only, so a restart reads each image once more; a new version clears the entry.
_images_unread: dict[str, tuple[str, int]] = {}
_filing: dict[tuple[str, bool], asyncio.Task] = {}
_put_failed: dict[str, str] = {}


class ModelNeeded(Exception):
    pass


class FilingHeld(Exception):
    def __init__(self, approval_id: str):
        super().__init__(f"filing is held for approval {approval_id}")
        self.approval_id = approval_id


async def _filer_call(tool: str, body: dict) -> dict:
    result = await execute_tool(tool, body, replace(FILER, policy=snapshot()))
    if result.status == "success":
        return json.loads(result.content)
    if result.status == "held":
        raise FilingHeld(result.approval_id)
    if _TRANSPORT_ERROR.fullmatch(result.content):
        raise NotesError(503, "The notes service could not be reached")
    failed = _GATEWAY_ERROR.fullmatch(result.content)
    raise NotesError(int(failed[1]), failed[2]) if failed else NotesError(502, result.content)


async def file_under(path: str, filing: Filing) -> dict:
    """File one inbox note through the tool check, so the change record sees it."""
    body = {
        "path": path,
        "topic": filing.topic,
        "reason": filing.reason,
        "kind": filing.kind or "",
        "filer": filing.filer,
        "image_text": filing.image_text,
    }
    if filing.maybe_lists:
        body["maybe_lists"] = list(filing.maybe_lists)
    return await _filer_call(FILING_TOOL, body)


async def _put_on_list(path: str, version: str, placed: placing.Placed) -> dict | None:
    """The put's answer, or None when it failed and the note should be filed instead."""
    body = {"path": path, "list": placed.list_id, "reason": placed.reason}
    try:
        return await _filer_call(PUT_TOOL, body)
    except FilingHeld:
        raise
    except Exception as exc:
        if isinstance(exc, NotesError) and exc.status >= 500:
            _put_failed[path] = version
            raise
        logger.warning("Notes filer: %s did not go on its list: %r", path, exc)
        return None


def _usage(usage: FilerUsage | None) -> dict | None:
    if usage is None:
        return None
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cost_usd": usage.cost_usd,
    }


async def file_note(path: str, allow_model: bool = True) -> dict:
    """File one inbox note; a second call for it while the first runs shares its answer."""
    running = _filing.get((path, allow_model))
    if running is None:
        running = asyncio.create_task(_file_note(path, allow_model))
        _filing[(path, allow_model)] = running
        running.add_done_callback(lambda _: _filing.pop((path, allow_model), None))
    return await asyncio.shield(running)


async def _file_note(path: str, allow_model: bool) -> dict:
    if not path.startswith(f"{INBOX}/"):
        raise ValueError("only an inbox note can be filed")
    held = await record_store.held_filing(path)
    if held is not None:
        raise FilingHeld(held)
    note = await read_note(path)
    names, _ = await topics()
    if not allow_model and tag_topic(note["text"], names) is None:
        raise ModelNeeded(path)
    version = note.get("version", "")
    seen = _images_unread.get(path)
    if seen is not None and seen[0] != version:
        del _images_unread[path]
        seen = None
    if seen is not None and seen[1] >= TEXT_TRIES_AFTER_IMAGES:
        raise NothingToFile("its images and its text could not be filed")

    may_place = allow_model and _put_failed.get(path) != version
    placed = await placing.place(note) if may_place else None
    maybe: tuple[str, ...] = ()
    if placed is not None and placed.sure:
        put = await _put_on_list(path, version, placed)
        if put is not None:
            return {
                "path": put["path"],
                "from": path,
                "list": put["list"],
                "topic": None,
                "new_topic": False,
                "kind": "link",
                "reason": placed.reason,
                "by_tag": False,
                "filer": FILER_VERSION,
                "usage": _usage(placed.usage),
            }
    elif placed is not None:
        maybe = (placed.list_id, *placed.maybe)

    def images_unread() -> None:
        _images_unread[path] = (version, 0)

    try:
        filing, usage = await file_text(
            note["text"],
            names,
            await project_topics(),
            use_images=seen is None,
            on_images_unread=images_unread,
        )
    except (FilerError, anthropic.APIError) as exc:
        unread = _images_unread.get(path)
        down = isinstance(exc, anthropic.APIError) and is_down(exc)
        if unread is not None and not down:
            _images_unread[path] = (version, unread[1] + 1)
        raise
    stored = await file_under(path, replace(filing, maybe_lists=maybe))
    _put_failed.pop(path, None)
    _images_unread.pop(path, None)
    return {
        "path": stored["path"],
        "from": path,
        "list": None,
        "topic": stored["topic"],
        "new_topic": filing.new_topic,
        "kind": filing.kind,
        "reason": filing.reason,
        "by_tag": filing.by_tag,
        "filer": filing.filer,
        "usage": _usage(usage),
    }


async def _undone_versions(paths: list[str]) -> dict[str, str]:
    """The asked notes an undo put back, by path and version; empty when the record cannot say."""
    try:
        return await record_store.undone_notes(paths)
    except Exception:
        logger.info("Notes sweep: could not read the undone notes", exc_info=True)
        return {}


async def _is_undone(path: str, undone: dict[str, str]) -> bool:
    """True when the note at this path is the one an undo put back, unedited since."""
    if path not in undone:
        return False
    try:
        return (await read_note(path)).get("version") == undone[path]
    except NotesError:
        return False


async def sweep_once(limit: int | None = None) -> dict:
    listing = await list_notes(folder=INBOX, limit=limit or settings.notes_sweep_batch)
    paths = [note["path"] for note in reversed(listing["notes"])]
    undone = await _undone_versions(paths)
    filed: list[dict] = []
    waiting = 0
    failed = 0
    model_down = False
    for path in paths:
        if await _is_undone(path, undone):
            continue
        try:
            result = await file_note(path, allow_model=not model_down)
        except anthropic.APIError as exc:
            if not is_down(exc):
                logger.warning("Notes sweep: the model refused %s: %s", path, exc)
                failed += 1
                continue
            if not model_down:
                logger.warning("Notes sweep: the model is down, tagged notes only: %s", exc)
            model_down = True
            waiting += 1
        except (ModelNeeded, NothingToFile, FilingHeld):
            waiting += 1
        except (FilerError, NotesError) as exc:
            logger.warning("Notes sweep: could not file %s: %s", path, exc)
            failed += 1
        else:
            filed.append({k: result[k] for k in ("path", "from", "topic", "by_tag")})
    return {
        "seen": len(paths),
        "filed": filed,
        "waiting": waiting,
        "failed": failed,
        "model_down": model_down,
    }
