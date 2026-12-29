import anthropic
from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.notes.client import NotesError
from app.notes.filer import file_text
from app.notes.filing import FilerError, NothingToFile
from app.notes.links import look_soon
from app.notes.projects import project_topics
from app.notes.service import FilingHeld, file_note, sweep_once

router = APIRouter()


class TryBody(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)
    topics: dict[str, int] = Field(default_factory=dict, max_length=200)
    projects: list[str] | None = Field(default=None, max_length=100)


class FileBody(BaseModel):
    path: str = Field(min_length=1, max_length=300)


class UsageOut(BaseModel):
    input_tokens: int
    output_tokens: int
    cost_usd: float | None


class TryOut(BaseModel):
    topic: str
    new_topic: bool
    kind: str | None
    reason: str
    by_tag: bool
    filer: str
    usage: UsageOut | None


@router.post("/filer/try", response_model=TryOut)
async def try_filer(body: TryBody) -> TryOut:
    """Dry run: files one text and never reads or writes a note."""
    if not body.text.strip():
        raise HTTPException(400, "text is empty")
    try:
        projects = await project_topics() if body.projects is None else body.projects
        filing, usage = await file_text(body.text, body.topics, projects)
    except NothingToFile as exc:
        raise HTTPException(400, "text is empty") from exc
    except FilerError as exc:
        raise HTTPException(502, f"The filer's answer could not be read: {exc}") from exc
    except anthropic.APIError as exc:
        raise HTTPException(502, "The model call failed") from exc
    return TryOut(
        topic=filing.topic,
        new_topic=filing.new_topic,
        kind=filing.kind,
        reason=filing.reason,
        by_tag=filing.by_tag,
        filer=filing.filer,
        usage=(
            UsageOut(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_usd=usage.cost_usd,
            )
            if usage
            else None
        ),
    )


@router.post("/file")
async def file_one(body: FileBody, background: BackgroundTasks) -> dict:
    """File one note, then open its links: the console calls this after each save."""
    background.add_task(look_soon)
    try:
        return await file_note(body.path)
    except FilingHeld as exc:
        return JSONResponse({"approval_id": exc.approval_id}, status_code=202)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except NotesError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    except FilerError as exc:
        raise HTTPException(502, f"The filer's answer could not be read: {exc}") from exc
    except anthropic.APIError as exc:
        raise HTTPException(502, "The model call failed") from exc


@router.post("/sweep")
async def sweep() -> dict:
    try:
        return await sweep_once()
    except NotesError as exc:
        raise HTTPException(exc.status, exc.detail) from exc
    except FilerError as exc:
        raise HTTPException(502, f"The filer's answer could not be read: {exc}") from exc
    except anthropic.APIError as exc:
        raise HTTPException(502, "The model call failed") from exc
