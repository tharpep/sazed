"""Links in results: a missing page loses its link, a Google redirect gets its real address."""

import asyncio
import json
import time
import uuid

import httpx
import pytest

from app import links
from app.jobs import service
from app.links import Found, clean_answer, clean_sources, rewrite
from app.routers import worker

GONE = "https://gone.example/a_(b)"
KEPT = "https://kept.example/x"
GOOGLE = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AbC_-9=="
REAL = "https://real.example/page"
FOUND = {GONE: Found(gone=True), GOOGLE: Found(real=REAL), KEPT: Found()}


@pytest.mark.parametrize(
    "text, expected",
    [
        (f"See [*the book*]({GONE}).", "See *the book*."),
        (f'See [the book]({GONE} "Title").', "See the book."),
        (f"![a chart]({GONE})", "a chart"),
        (f"True [30]({GONE}).", "True [30]."),
        (f"Sources:\n- {GONE}\n- {KEPT}\n", f"Sources:\n- {KEPT}\n"),
        (f"Sources:\n* <{GONE}>", "Sources:\n"),
        (f"1. {GONE}\n2. {KEPT}", f"1. `{GONE}`\n2. {KEPT}"),
        (f"Call {GONE}, then stop.", f"Call `{GONE}`, then stop."),
        (f"**{GONE}**", f"**`{GONE}`**"),
        (f"[{GONE}]({GONE})", f"`{GONE}`"),
        (f"[see https://a.example]({GONE})", "see https://a.example"),
        (f"[![alt](https://a.example/i.png)]({GONE})", "![alt](https://a.example/i.png)"),
        (f"- {KEPT}\n- {GONE}\n  A guide", f"- {KEPT}\n- `{GONE}`\n  A guide"),
        (f"- {KEPT}\n\n- {GONE}\n\n  A guide", f"- {KEPT}\n\n- `{GONE}`\n\n  A guide"),
        (f"[Guide: {GONE}]({GONE})", f"Guide: `{GONE}`"),
        (f"```\r\nls\r\n```\r\n[x]({GONE})", "```\r\nls\r\n```\r\nx"),
        (f"- a\n  - {GONE}\n  - {KEPT}\n", f"- a\n  - {KEPT}\n"),
        (f"```sh\nls\n```\n\n[x]({GONE})", "```sh\nls\n```\n\nx"),
        (f"- ```\n  {GONE}\n  ```\n- [x]({GONE})", f"- ```\n  {GONE}\n  ```\n- x"),
        (f"```ls``` runs\n[x]({GONE})", "```ls``` runs\nx"),
        (f"| {GONE} | {KEPT} |", f"| `{GONE}` | {KEPT} |"),
    ],
)
def test_a_missing_page_loses_its_link_and_keeps_its_words(text, expected):
    assert rewrite(text, FOUND) == (expected, 1)


@pytest.mark.parametrize(
    "text",
    [
        f"See [this]({KEPT}) and {KEPT}.",
        f"`curl {GONE}`",
        f"``a ` {GONE}``",
        f"```sh\ncurl {GONE}\n```",
        f"~~~\n{GONE}\n```\n{GONE}\n~~~",
        f"```\n{GONE}",
        f"1. a\n\n    ```sh\n    curl {GONE}\n\n    curl {GONE}\n    ```",
        f"> ```\n> {GONE}\n> ```",
        f"{GONE}<305::AID>",
        "[no link] (words) https://",
    ],
)
def test_code_and_kept_links_stay_as_they_were(text):
    assert rewrite(text, FOUND) == (text, 0)


@pytest.mark.parametrize(
    "address",
    [
        "https://a.example/{id}",
        "https://a.example/x...",
        "https://a.example/…",
        "https://a.example/é",
    ],
)
async def test_a_placeholder_is_not_looked_up(monkeypatch, address):
    asked = answers(monkeypatch, {})
    await clean_answer(f"Call {address} now")
    assert asked == []


def test_a_stray_backtick_does_not_hide_later_links():
    text = f"A ` alone.\n\n[book]({GONE}) and ` again."
    assert rewrite(text, FOUND) == ("A ` alone.\n\nbook and ` again.", 1)


def test_a_google_redirect_gets_its_real_address():
    text = f"[USDA]({GOOGLE}), {GOOGLE}\n- <{GOOGLE}>"
    assert rewrite(text, FOUND) == (f"[USDA]({REAL}), {REAL}\n- <{REAL}>", 0)


def test_a_real_address_cannot_end_the_link_early():
    found = {GOOGLE: Found(real="https://r.example/a)b(c|d")}
    assert rewrite(f"[x]({GOOGLE})", found)[0] == "[x](https://r.example/a%29b%28c%7Cd)"


def test_the_same_missing_page_counts_once():
    assert rewrite(f"[a]({GONE}) [b]({GONE})", FOUND) == ("a b", 1)


@pytest.mark.parametrize(
    "text",
    [
        "[" * 200_000,
        "[a" * 100_000,
        "[a](" * 50_000,
        "`" * 200_000,
        "` `` " * 40_000,
        "```\n" * 50_000,
        "https://a(" * 20_000,
        "https://" * 25_000,
        "[a](https://a.example/ " * 9_000,
        "".join("`" * n + " " for n in range(1, 600)),
        "".join("`" * n + " " for n in range(1, 360)) + "a" * 130_000,
        "```\na\n" * 30_000,
        " " * 200_000,
    ],
    ids=range(13),
)
def test_hostile_text_is_read_quickly(text):
    started = time.monotonic()
    rewrite(text, FOUND)
    assert time.monotonic() - started < 3


def answers(monkeypatch, states, status=200):
    """The gateway answering {url: (state, leads_to)}; returns the lists it was asked for."""
    asked = []

    def answer(request):
        assert request.url.path == "/links/check"
        urls = json.loads(request.content)["urls"]
        asked.append(urls)
        found = [(url, *states.get(url, ("ok", ""))) for url in urls]
        body = {"links": [{"url": u, "state": s, "leads_to": to} for u, s, to in found]}
        return httpx.Response(status, json=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(links, "get_client", lambda: client)
    monkeypatch.setattr(links.settings, "gateway_url", "http://gateway")
    return asked


async def test_an_answer_says_how_many_links_went(monkeypatch):
    other = "https://also-gone.example/"
    asked = answers(monkeypatch, {GONE: ("missing", ""), other: ("missing", "")})
    one = await clean_answer(f"[a]({GONE}) [k]({KEPT})\n")
    assert one == f"a [k]({KEPT})\n\n_1 link was removed because its page doesn't exist._"
    two = await clean_answer(f"[a]({GONE}) [b]({other})")
    assert two == "a b\n\n_2 links were removed because their pages don't exist._"
    assert asked[0] == [GONE, KEPT]


@pytest.mark.parametrize("state", ["blocked", "not_allowed", "ok"])
async def test_only_a_missing_page_loses_its_link(monkeypatch, state):
    answers(monkeypatch, {GONE: (state, "")})
    assert await clean_answer(f"[a]({GONE})") == f"[a]({GONE})"


async def test_an_answer_is_kept_whole_when_the_gateway_fails(monkeypatch):
    answers(monkeypatch, {GONE: ("missing", "")}, status=502)
    assert await clean_answer(f"[a]({GONE})") == f"[a]({GONE})"


async def test_a_bare_scheme_does_not_stop_the_others_being_checked(monkeypatch):
    asked = answers(monkeypatch, {GONE: ("missing", "")})
    assert (await clean_answer(f"Use https://, not http://. [a]({GONE})")).startswith("Use")
    assert asked == [[GONE]]


async def test_a_slow_gateway_is_not_waited_for(monkeypatch):
    async def answer(request):
        await asyncio.sleep(30)

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    monkeypatch.setattr(links, "get_client", lambda: client)
    monkeypatch.setattr(links, "WAIT_SECONDS", 0.05)
    assert await clean_answer(f"[a]({GONE})") == f"[a]({GONE})"


def test_the_check_ends_before_the_worker_gives_up():
    assert links.WAIT_SECONDS < 30


async def test_an_answer_that_breaks_the_check_is_kept_whole(monkeypatch):
    answers(monkeypatch, {})
    deep = "[" * 100_000
    assert await clean_answer(deep) == deep

    def broken(text):
        raise RuntimeError("bug")

    monkeypatch.setattr(links, "_links", broken)
    assert await clean_answer(f"[a]({GONE})") == f"[a]({GONE})"


async def test_a_json_answer_is_left_alone(monkeypatch):
    asked = answers(monkeypatch, {GONE: ("missing", "")})
    text = json.dumps([{"sources": [GONE]}])
    assert await clean_answer(text) == text
    assert asked == []


async def test_at_most_200_addresses_are_asked_about(monkeypatch):
    asked = answers(monkeypatch, {})
    await clean_answer("\n".join(f"- https://a.example/{n}" for n in range(300)))
    assert [len(urls) for urls in asked] == [200]


async def test_source_lists_lose_missing_pages_and_repeats(monkeypatch):
    states = {GONE: ("missing", ""), GOOGLE: ("blocked", REAL)}
    asked = answers(monkeypatch, states)
    lists = [[GONE, GOOGLE, REAL, "see the docs"], [], [KEPT]]
    assert await clean_sources(lists) == [[REAL], [], [KEPT]]
    assert len(asked) == 1


@pytest.fixture
def finished(monkeypatch):
    """The results the finish route stored for a job of the given kind and params."""
    stored = []
    job = {"id": uuid.uuid4(), "status": "running", "agent": "claude", "profile": "research"}

    async def get_job(job_id):
        return job

    async def finish_job(job_id, status, result, *rest):
        stored.append(result)
        return {**job, "status": status, "result": result}

    async def on_finished(done):
        return None

    async def clean(text):
        return text + " (checked)"

    monkeypatch.setattr(worker.store, "get_job", get_job)
    monkeypatch.setattr(worker.store, "finish_job", finish_job)
    monkeypatch.setattr(worker.service, "on_finished", on_finished)
    monkeypatch.setattr(worker.links, "clean_answer", clean)

    async def finish(kind, params, now="running", **body):
        job.update(kind=kind, params=params, status=now)
        request = worker.FinishRequest(**{"status": "succeeded", "result": "R", **body})
        await worker.finish(job["id"], request)
        return stored[-1]

    return finish


async def test_a_research_answer_is_checked_before_it_is_stored(finished):
    assert await finished("research", {"question": "Q"}) == "R (checked)"


async def test_other_results_are_stored_as_they_came(finished):
    assert await finished("research", {"timeout_s": 900}) == "R"
    assert await finished("second_opinion", {}) == "R"
    assert await finished("research", {"question": "Q"}, status="failed", error="x") == "R"
    assert await finished("research", {"question": "Q"}, now="cancelled") == "R"
    assert not service.is_research_answer({"kind": "research", "params": None})
