"""The notes filer: one cheap model call decides a topic for one note."""

import base64
import dataclasses
import json
import logging
import re
from collections.abc import Callable, Sequence

import anthropic

from app.agent.client import get_client, model_params, schedule_llm_log
from app.agent.json_utils import strip_json_fence
from app.config import settings
from app.notes.client import NotesError, read_image
from app.notes.filing import KINDS, FilerError, FilerUsage, Filing, NothingToFile
from app.notes.prompt import SYSTEM
from app.pricing import estimate_cost_usd

logger = logging.getLogger(__name__)

_TAG = re.compile(r"(?<![\w/#&])#([A-Za-z][A-Za-z0-9_-]*)")
IMAGE_LINE = re.compile(r"^\s*!\[[^\]]*\]\(/?(attachments/[^)\s]+)\)\s*$")
TOPIC = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &'-]{0,39}")
_NOTE_CHARS = 2000
_REASON_CHARS = 200
_IMAGE_TEXT_CHARS = 2000
MAX_IMAGES = 4
# Anthropic's 5 MB image limit applies to the base64 form, which is 4/3 the raw size.
MAX_IMAGE_BYTES = 3_700_000
TEXT_MAX_TOKENS = 300
IMAGE_MAX_TOKENS = (1200, 2500)
ANSWER_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "topic": {"type": "string"},
            "kind": {"type": "string", "enum": list(KINDS)},
            "reason": {"type": "string"},
            "image_text": {"type": "string"},
        },
        "required": ["topic", "kind", "reason", "image_text"],
        "additionalProperties": False,
    },
}


def without_images(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not IMAGE_LINE.match(line))


def image_paths(text: str) -> list[str]:
    found = (IMAGE_LINE.match(line) for line in text.splitlines())
    return [match.group(1) for match in found if match][:MAX_IMAGES]


async def read_images(paths: Sequence[str]) -> list[tuple[bytes, str]]:
    """Return every image's bytes and type, or none when any one cannot be read."""
    images = []
    for path in paths:
        try:
            data, media_type = await read_image(path)
        except NotesError as exc:
            logger.warning("Notes filer: could not read %s, filing on the text: %s", path, exc)
            return []
        if len(data) > MAX_IMAGE_BYTES:
            logger.warning("Notes filer: %s is %d bytes, too big to send", path, len(data))
            continue
        images.append((data, media_type))
    return images


def _squash(name: str) -> str:
    return re.sub(r"[\s_-]+", "", name).casefold()


def tag_topic(text: str, topics: dict[str, int]) -> tuple[str, str] | None:
    match = _TAG.search(text)
    if match is None:
        return None
    tag = match.group(1)
    for name in topics:
        if _squash(name) == _squash(tag):
            return name, tag
    spaced = re.sub(r"[-_]", " ", tag)
    return spaced[0].upper() + spaced[1:], tag


def _new_projects(topics: dict[str, int], projects: Sequence[str]) -> list[str]:
    taken = {name.casefold() for name in topics}
    return [p for p in projects if p.casefold() not in taken]


def messages_for(
    text: str,
    topics: dict[str, int],
    projects: Sequence[str] = (),
    images: Sequence[tuple[bytes, str]] = (),
) -> list[dict]:
    listed = ", ".join(f"{name} ({count})" for name, count in topics.items()) or "(none yet)"
    content = f"Existing topics, with how many notes each holds: {listed}\n"
    fresh = _new_projects(topics, projects)
    if fresh:
        content += f"His projects with no topic yet: {', '.join(fresh)}\n"
    content += f"\n<note>\n{text[:_NOTE_CHARS]}\n</note>"
    if not images:
        return [{"role": "user", "content": content}]
    blocks: list[dict] = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64.standard_b64encode(data).decode("ascii"),
            },
        }
        for data, media_type in images
    ]
    blocks.append({"type": "text", "text": content})
    return [{"role": "user", "content": blocks}]


def parse_filing(answer: str, topics: dict[str, int], projects: Sequence[str] = ()) -> Filing:
    try:
        data = json.loads(strip_json_fence(answer))
    except ValueError as exc:
        raise FilerError("answer is not JSON") from exc
    if not isinstance(data, dict):
        raise FilerError("answer is not a JSON object")
    topic = data.get("topic")
    if not isinstance(topic, str) or not TOPIC.fullmatch(topic.strip()):
        raise FilerError("topic is missing or malformed")
    topic = topic.strip()
    existing = next((name for name in topics if name.casefold() == topic.casefold()), None)
    project = next((p for p in projects if p.casefold() == topic.casefold()), None)
    reason = data.get("reason")
    if not isinstance(reason, str):
        raise FilerError("reason is not a string")
    reason = " ".join(reason.split())[:_REASON_CHARS].strip()
    if not reason:
        raise FilerError("reason is empty")
    kind = data.get("kind")
    kind = kind.lower() if isinstance(kind, str) else None
    image_text = data.get("image_text")
    return Filing(
        topic=existing or project or topic,
        new_topic=existing is None,
        kind=kind if kind in KINDS else None,
        reason=reason,
        by_tag=False,
        image_text=image_text.strip()[:_IMAGE_TEXT_CHARS] if isinstance(image_text, str) else "",
    )


def is_refusal(exc: anthropic.APIStatusError) -> bool:
    """A 4xx other than 429: the request itself was refused, so resending it cannot help."""
    return exc.status_code < 500 and exc.status_code != 429


async def file_text(
    text: str,
    topics: dict[str, int],
    projects: Sequence[str] = (),
    use_images: bool = True,
    on_images_unread: Callable[[], None] | None = None,
) -> tuple[Filing, FilerUsage | None]:
    paths = image_paths(text) if use_images else []
    text = without_images(text).strip()
    if not text and not paths:
        raise NothingToFile("text is empty")
    tagged = tag_topic(text, topics)
    if tagged is not None:
        topic, tag = tagged
        filing = Filing(
            topic=topic,
            new_topic=topic not in topics,
            kind=None,
            reason=f"Because you typed #{tag}.",
            by_tag=True,
        )
        return filing, None
    images = await read_images(paths)
    if not text and not images:
        raise NothingToFile("its images could not be read")
    spent: list[FilerUsage] = []
    if images:
        for max_tokens in IMAGE_MAX_TOKENS:
            try:
                filing = await _ask(text, topics, projects, images, max_tokens, spent)
            except anthropic.APIStatusError as exc:
                if not is_refusal(exc):
                    raise
                logger.warning("Notes filer: the model refused the images: %s", exc)
                break
            except FilerError as exc:
                logger.warning("Notes filer: unreadable answer with images: %s", exc)
                continue
            return filing, _total(spent)
        # The caller records this so the next sweep never sends these images again.
        if on_images_unread is not None:
            on_images_unread()
        if not text:
            raise NothingToFile("the model could not read its images")
    filing = await _ask(text, topics, projects, (), TEXT_MAX_TOKENS, spent)
    return filing, _total(spent)


async def _ask(
    text: str,
    topics: dict[str, int],
    projects: Sequence[str],
    images: Sequence[tuple[bytes, str]],
    max_tokens: int,
    spent: list[FilerUsage],
) -> Filing:
    resp = await get_client().messages.create(
        model=settings.haiku_model,
        **model_params(settings.haiku_model),
        max_tokens=max_tokens,
        output_config={"format": ANSWER_FORMAT},
        system=SYSTEM,
        messages=messages_for(text, topics, projects, images),
    )
    if settings.llm_cost_tracking:
        schedule_llm_log(None, None, settings.haiku_model, "note_file", resp)
    usage = getattr(resp, "usage", None)
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    cost = estimate_cost_usd(settings.haiku_model, input_tokens, output_tokens)
    spent.append(FilerUsage(input_tokens, output_tokens, cost))
    if getattr(resp, "stop_reason", None) == "max_tokens":
        raise FilerError("the answer was cut off")
    answer = next((block.text for block in resp.content if block.type == "text"), None)
    if answer is None:
        raise FilerError("the model returned no text")
    filing = parse_filing(answer, topics, projects)
    return filing if images else dataclasses.replace(filing, image_text="")


def _total(spent: Sequence[FilerUsage]) -> FilerUsage:
    costs = [u.cost_usd for u in spent]
    return FilerUsage(
        sum(u.input_tokens for u in spent),
        sum(u.output_tokens for u in spent),
        None if None in costs else sum(c for c in costs if c is not None),
    )
