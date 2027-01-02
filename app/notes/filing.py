"""Shapes shared by the notes filer and its routes."""

from dataclasses import dataclass

FILER_VERSION = "6"
KINDS = ("idea", "list", "link", "reference", "todo")


class FilerError(Exception):
    """The model's answer could not be turned into a filing."""


class NothingToFile(ValueError):
    """The note has neither text nor an image."""


@dataclass(frozen=True)
class Filing:
    topic: str
    new_topic: bool
    kind: str | None
    reason: str
    by_tag: bool
    filer: str = FILER_VERSION
    image_text: str = ""
    maybe_lists: tuple[str, ...] = ()


@dataclass(frozen=True)
class FilerUsage:
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
