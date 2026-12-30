"""The base of request bodies whose text goes to Postgres."""

from typing import Any

from pydantic import BaseModel, field_validator


class StoredBody(BaseModel):
    @field_validator("*")
    @classmethod
    def _no_nul(cls, value: Any) -> Any:
        """Refuse NUL, which Postgres text cannot hold."""
        texts = value if isinstance(value, list) else [value]
        if any(isinstance(text, str) and "\x00" in text for text in texts):
            raise ValueError("can't hold a NUL")
        return value
