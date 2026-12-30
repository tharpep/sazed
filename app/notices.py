"""Phone notices. Sazed names the kind and the ids it has; the gateway's rule for that kind
(api-gateway app/notices.py) sets priority, expiry, the button and the console screen it opens.
No rule lives here or at a call site."""

import asyncio
import logging
from typing import Literal

import httpx

from app.config import settings
from app.http_client import get_client

logger = logging.getLogger(__name__)

NoticeKind = Literal[
    "question",
    "permission",
    "merge_call",
    "run_failed",
    "spend_warning",
    "job_done",
    "routine",
    "asked",
    "service_down",
    "app_down",
    "storage_warning",
    "deploy_failed",
    "bill",
    "task",
    "session_quiet",
    "recovered",
]

# Pushover's own limits; the gateway clamps further for a phone's line.
_TITLE_MAX = 250
_MESSAGE_MAX = 1024
RETRY_DELAYS = (1.0, 4.0)


async def notify_simple(
    kind: NoticeKind,
    title: str,
    body: str,
    refs: dict[str, str] | None = None,
    *,
    retry: bool = False,
    url: str | None = None,
    subjects: list[str] | None = None,
    level: int | None = None,
    buzz_id: str | None = None,
) -> bool:
    """One Pushover message linking to its refs and `url`; True once the gateway took it."""
    own_link = bool(buzz_id) or kind == "asked"
    payload = {
        "kind": kind,
        "title": title[:_TITLE_MAX],
        "message": body[:_MESSAGE_MAX] or "(no details)",
        "refs": (refs or {}) | ({"url": url} if url and not own_link else {}),
    }
    buzz = {"url": url if own_link else None, "buzz_id": buzz_id}
    extra = {"subjects": subjects or None, "level": level} | buzz
    payload |= {key: value for key, value in extra.items() if value is not None}
    for delay in (*(RETRY_DELAYS if retry else ()), None):
        try:
            resp = await get_client().post(
                f"{settings.gateway_url}/notify",
                json=payload,
                headers={"X-API-Key": settings.gateway_api_key},
                timeout=30.0,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            logger.warning("Notification failed: %s", title, exc_info=True)
        except httpx.HTTPError:
            logger.warning("Notification failed: %s", title, exc_info=True)
            break
        else:
            if resp.is_success:
                return True
            logger.warning("Notification refused (%s): %s", resp.status_code, title)
            if resp.status_code < 500 and resp.status_code != 429:
                break
        if delay is None:
            break
        await asyncio.sleep(delay)
    return False
