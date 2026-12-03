"""Filing real notes: one captured note, and the sweep over the inbox."""

import logging

import anthropic

from app.config import settings
from app.notes.client import NotesError, file_under, list_notes, read_note, topics
from app.notes.filer import file_text, tag_topic
from app.notes.filing import FilerError, NothingToFile
from app.notes.projects import project_topics

logger = logging.getLogger(__name__)

INBOX = "inbox"


TEXT_TRIES_AFTER_IMAGES = 2

# Notes whose images the model could not read: path -> (note version, failed text-only calls).
# In process only, so a restart reads each image once more; a new version clears the entry.
_images_unread: dict[str, tuple[str, int]] = {}


class ModelNeeded(Exception):
    pass


async def file_note(path: str, allow_model: bool = True) -> dict:
    if not path.startswith(f"{INBOX}/"):
        raise ValueError("only an inbox note can be filed")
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
        down = isinstance(exc, anthropic.APIError) and model_is_down(exc)
        if unread is not None and not down:
            _images_unread[path] = (version, unread[1] + 1)
        raise
    stored = await file_under(path, filing)
    _images_unread.pop(path, None)
    return {
        "path": stored["path"],
        "from": path,
        "topic": stored["topic"],
        "new_topic": filing.new_topic,
        "kind": filing.kind,
        "reason": filing.reason,
        "by_tag": filing.by_tag,
        "filer": filing.filer,
        "usage": (
            {
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cost_usd": usage.cost_usd,
            }
            if usage
            else None
        ),
    }


def model_is_down(exc: anthropic.APIError) -> bool:
    if isinstance(exc, anthropic.APIConnectionError | anthropic.RateLimitError):
        return True
    return isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500


async def sweep_once(limit: int | None = None) -> dict:
    listing = await list_notes(folder=INBOX, limit=limit or settings.notes_sweep_batch)
    paths = [note["path"] for note in reversed(listing["notes"])]
    filed: list[dict] = []
    waiting = 0
    failed = 0
    model_down = False
    for path in paths:
        try:
            result = await file_note(path, allow_model=not model_down)
        except anthropic.APIError as exc:
            if not model_is_down(exc):
                logger.warning("Notes sweep: the model refused %s: %s", path, exc)
                failed += 1
                continue
            if not model_down:
                logger.warning("Notes sweep: the model is down, tagged notes only: %s", exc)
            model_down = True
            waiting += 1
        except (ModelNeeded, NothingToFile):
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
