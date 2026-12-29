"""Opening saved links: what is due is opened and kept, and one failure stays alone."""

import asyncio

import pytest

from app.notes import links
from app.notes.client import NotesError

PAGE = {"state": "ok", "title": "T", "line": "", "words": "W", "picture": None}


@pytest.fixture
def service(monkeypatch):
    state = {"due": [], "opened": [], "kept": [], "open": lambda url: PAGE, "at_once": 0, "most": 0}

    async def links_due(limit):
        waiting = [u for u in state["due"] if u not in [k for k, _ in state["kept"]]]
        return [{"url": url, "picture": True} for url in waiting[:limit]]

    async def open_link(url, picture):
        assert picture is True
        state["opened"].append(url)
        state["at_once"] += 1
        state["most"] = max(state["most"], state["at_once"])
        await asyncio.sleep(0)
        state["at_once"] -= 1
        answer = state["open"](url)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def put_link(url, page):
        state["kept"].append((url, page))

    monkeypatch.setattr(links.client, "links_due", links_due)
    monkeypatch.setattr(links.client, "open_link", open_link)
    monkeypatch.setattr(links.client, "put_link", put_link)
    monkeypatch.setattr(links, "_looking", asyncio.Lock())
    return state


async def test_what_a_page_says_is_kept(service):
    service["due"] = ["a"]
    assert await links.look_at_links() == 1
    assert service["kept"] == [("a", PAGE)]


@pytest.mark.parametrize(
    "error", [NotesError(503, "down"), NotesError(404, "old"), ValueError("html")]
)
async def test_one_link_that_fails_does_not_stop_the_others(service, error):
    service["due"] = ["a", "b"]
    service["open"] = lambda url: error if url == "a" else PAGE
    assert await links.look_at_links() == 1
    assert service["kept"] == [("b", PAGE)]


async def test_a_look_is_bounded(service):
    service["due"] = [str(n) for n in range(30)]
    assert await links.look_at_links() == links.PER_LOOK
    assert service["most"] == links.AT_ONCE


async def test_two_looks_at_once_open_a_page_once(service):
    service["due"] = ["a"]
    await asyncio.gather(links.look_at_links(), links.look_at_links())
    assert service["opened"] == ["a"]


@pytest.mark.parametrize("status", [422, 500, 502])
async def test_a_page_that_breaks_the_opener_is_recorded_so_it_cannot_block_the_rest(
    service, status
):
    service["due"] = ["a"]
    service["open"] = lambda url: NotesError(status, "no")
    await links.look_at_links()
    assert service["kept"] == [("a", {"state": "blocked"})]


async def test_the_sweep_does_not_wait_for_a_look_that_is_running(service):
    service["due"] = ["a"]
    async with links._looking:
        assert await links.sweep_links() == 0
    assert await links.sweep_links() == 1


async def test_many_saves_leave_at_most_one_look_waiting(service, monkeypatch):
    monkeypatch.setattr(links, "_soon", None)
    monkeypatch.setattr(links, "_next", None)
    looks = []

    async def look_at_links():
        looks.append(1)
        await asyncio.sleep(0)

    monkeypatch.setattr(links, "look_at_links", look_at_links)
    for _ in range(5):
        links.look_soon()
    await links._next
    assert looks == [1, 1]


async def test_stopping_ends_the_looks_still_running(monkeypatch):
    monkeypatch.setattr(links, "_soon", None)
    monkeypatch.setattr(links, "_next", None)

    async def look_at_links():
        await asyncio.Event().wait()

    monkeypatch.setattr(links, "look_at_links", look_at_links)
    links.look_soon()
    links.look_soon()
    await asyncio.sleep(0)
    await asyncio.wait_for(links.stop(), 1)
    assert links._soon.done() and links._next.done()


@pytest.mark.parametrize("error", [NotesError(503, "down"), ValueError("html")])
async def test_a_look_after_a_save_is_quiet_when_the_service_is_down(monkeypatch, error):
    async def down(limit):
        raise error

    monkeypatch.setattr(links.client, "links_due", down)
    monkeypatch.setattr(links, "_looking", asyncio.Lock())
    monkeypatch.setattr(links, "_soon", None)
    links.look_soon()
    await links._soon
