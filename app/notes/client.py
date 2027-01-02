"""Sazed's client for Pryce's notes, which live behind the gateway's /vault routes."""

import httpx

from app.config import settings
from app.http_client import get_client

_DETAIL_CHARS = 200


class NotesError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return body["detail"]
    return resp.text[:_DETAIL_CHARS]


async def _call(
    method: str, path: str, base: str = "/vault", timeout: float = 30.0, **kwargs
) -> dict:
    client = get_client()
    try:
        resp = await getattr(client, method)(
            f"{settings.gateway_url}{base}{path}",
            headers={"X-API-Key": settings.gateway_api_key},
            timeout=timeout,
            **kwargs,
        )
    except httpx.HTTPError as exc:
        raise NotesError(503, "The notes service could not be reached") from exc
    if not resp.is_success:
        raise NotesError(resp.status_code, _detail(resp))
    return resp.json()


async def list_notes(
    folder: str | list[str] | None = None,
    topic: str = "",
    query: str = "",
    limit: int = 50,
    offset: int = 0,
    meaning: bool = False,
) -> dict:
    params: dict[str, str | int | list[str]] = {"limit": limit, "offset": offset}
    if folder:
        params["folder"] = folder
    if topic:
        params["topic"] = topic
    if query:
        params["q"] = query
    if meaning:
        params["meaning"] = "true"
    return await _call("get", "/notes", params=params)


async def read_note(path: str) -> dict:
    return await _call("get", "/note", params={"path": path})


async def capture(content: str, source: str, capture_id: str) -> dict:
    """Save a note, or return the first note of a link saved before, marked `repeat`."""
    return await _call(
        "post",
        "/capture",
        json={"content": content, "source": source, "capture_id": capture_id},
    )


async def attach(picture: str, capture_id: str, n: int = 1) -> str:
    """Store one base64 picture for a note about to be captured, and return its path."""
    body = {"capture_id": capture_id, "n": n, "data": picture}
    return (await _call("post", "/attachments", json=body))["path"]


async def links_due(limit: int) -> list[dict]:
    """The saved links to open now, each with whether its picture is still wanted."""
    return (await _call("get", "/links/due", params={"limit": limit}))["links"]


async def open_link(url: str, picture: bool) -> dict:
    """What the page at an address says, as the gateway's page opener found it."""
    body = {"url": url, "picture": picture}
    return await _call("post", "/open", base="/links", timeout=75.0, json=body)


async def put_link(url: str, page: dict) -> dict:
    return await _call("post", "/links", json={"url": url, **page})


async def put_facts(url: str, facts: dict[str, dict]) -> dict:
    """Keep what a saved page says for each asked fact; a null value means it does not say."""
    return await _call("post", "/links/facts", json={"url": url, "facts": facts})


async def lists() -> dict:
    """Every list with its items, and the saved links that wait for a list."""
    return await _call("get", "/lists")


async def list_keeps(list_id: str, **keeps) -> dict:
    """Fill in what a list keeps where it has nothing yet, and return the list."""
    return await _call("post", "/lists/keeps", json={"list": list_id, **keeps})


async def topics() -> tuple[dict[str, int], int]:
    body = await _call("get", "/topics")
    return {t["name"]: t["count"] for t in body["topics"]}, body["unfiled"]


async def read_image(path: str) -> tuple[bytes, str]:
    """Return one stored image's bytes and media type."""
    try:
        resp = await get_client().get(
            f"{settings.gateway_url}/vault/attachment",
            params={"path": path},
            headers={"X-API-Key": settings.gateway_api_key},
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        raise NotesError(503, "The notes service could not be reached") from exc
    if not resp.is_success:
        raise NotesError(resp.status_code, _detail(resp))
    return resp.content, resp.headers.get("content-type", "").split(";")[0].strip()
