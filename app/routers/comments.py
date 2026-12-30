"""Comments on a project's page: Pryce posts, changes and undoes them; Claude or Sazed answers."""

import uuid
from typing import Annotated, Literal, Self

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.board import comment_answers, comments

router = APIRouter()


def _words(limit: int) -> type[str]:
    return Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=limit, pattern=r"^[^\x00]*$"
        ),
    ]


Reader = Literal["claude", "sazed"]
Text = _words(2000)


class On(BaseModel):
    kind: Literal["part", "step", "past", "project"]
    id: _words(200)
    name: _words(300)


class CommentIn(BaseModel):
    id: uuid.UUID | None = None
    on: On
    text: Text
    reader: Reader


class CommentChange(BaseModel):
    closed: bool | None = None
    picked: _words(200) | None = None
    reader: Reader | None = None
    text: Text | None = None


class Answer(BaseModel):
    by: _words(100)
    answer: Text
    state: Literal["done", "asks", "failed"]
    choices: list[_words(60)] | None = Field(None, max_length=4)
    press: _words(100) | None = None

    @model_validator(mode="after")
    def _only_a_question_has_choices(self) -> Self:
        if self.choices and self.state != "asks":
            raise ValueError("choices go with state asks")
        return self


def _error(e: comments.CommentError) -> HTTPException:
    return HTTPException(e.status, str(e))


@router.get("/projects/{slug}/comments")
async def list_comments(slug: str):
    try:
        return {"comments": await comments.list_comments(slug)}
    except comments.CommentError as e:
        raise _error(e) from e


@router.post("/projects/{slug}/comments", status_code=201)
async def post_comment(slug: str, body: CommentIn):
    try:
        return await comments.post(slug, **body.model_dump())
    except comments.CommentError as e:
        raise _error(e) from e


@router.patch("/comments/{comment_id}")
async def change_comment(comment_id: uuid.UUID, body: CommentChange):
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(422, "Nothing to update")
    try:
        return await comments.change(comment_id, **fields)
    except comments.CommentError as e:
        raise _error(e) from e


@router.post("/comments/{comment_id}/answer")
async def answer_comment(comment_id: uuid.UUID, body: Answer):
    try:
        return await comments.answer(comment_id, **body.model_dump())
    except comments.CommentError as e:
        raise _error(e) from e


@router.post("/comments/{comment_id}/undo")
async def undo_comment(comment_id: uuid.UUID):
    try:
        return await comment_answers.undo(comment_id)
    except comments.CommentError as e:
        raise _error(e) from e
