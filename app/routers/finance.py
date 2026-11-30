"""Finance proxy — forwards /finance/* requests to the api-gateway."""

from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from app.config import settings
from app.http_client import get_client

router = APIRouter(tags=["finance"])

_TIMEOUT = 30.0


def _gateway_url(path: str) -> str:
    return f"{settings.gateway_url.rstrip('/')}{path}"


def _headers() -> dict[str, str]:
    return {"X-API-Key": settings.gateway_api_key}


async def _proxy(method: str, path: str, **kwargs) -> Response:
    if not settings.gateway_url:
        raise HTTPException(503, "Gateway URL not configured")
    try:
        resp = await get_client().request(
            method,
            _gateway_url(path),
            headers={**_headers(), **kwargs.pop("headers", {})},
            timeout=_TIMEOUT,
            **kwargs,
        )
    except httpx.TimeoutException:
        raise HTTPException(504, "Gateway timed out")
    except httpx.RequestError as e:
        raise HTTPException(502, f"Gateway unreachable: {e}")

    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "application/json"),
    )


@router.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def forward(path: str, request: Request):
    """Forward any finance request to the gateway unchanged."""
    if ".." in path.split("/"):
        raise HTTPException(404, "Not found")
    kwargs: dict = {"params": request.query_params}
    body = await request.body()
    if body:
        kwargs["content"] = body
        content_type = request.headers.get("content-type")
        if content_type:
            kwargs["headers"] = {"Content-Type": content_type}
    return await _proxy(request.method, f"/finance/{quote(path, safe='/')}", **kwargs)
