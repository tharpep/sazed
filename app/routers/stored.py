"""Request bodies whose text goes to Postgres, and the 422 for a body that is refused."""

import re
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

_UNSTORABLE = re.compile(r"[\x00\ud800-\udfff]")


class StoredBody(BaseModel):
    @field_validator("*")
    @classmethod
    def _storable(cls, value: Any) -> Any:
        """Refuse what Postgres text cannot hold: NUL and lone surrogates."""
        texts = value if isinstance(value, list) else [value]
        if any(isinstance(text, str) and _UNSTORABLE.search(text) for text in texts):
            raise ValueError("can't hold a NUL or a lone surrogate")
        return value


async def refused(_: Request, error: RequestValidationError) -> JSONResponse:
    """FastAPI's 422 without `input` and `ctx`: a lone surrogate sent back cannot be encoded."""
    kept = [{k: v for k, v in one.items() if k not in ("input", "ctx")} for one in error.errors()]
    return JSONResponse({"detail": jsonable_encoder(kept)}, 422)
