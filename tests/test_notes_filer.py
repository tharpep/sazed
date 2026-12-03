import base64
import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from app.config import settings
from app.notes import filer
from app.notes.client import NotesError
from app.notes.filer import file_text, messages_for, parse_filing, tag_topic
from app.notes.filing import FilerError, NothingToFile
from app.notes.prompt import SYSTEM

TOPICS = {"Homelab": 3, "New job": 1}


def answer(**over):
    data = {"topic": "Homelab", "kind": "idea", "reason": "Because it names the server."}
    data.update(over)
    return json.dumps(data)


def fake_client(text, calls):
    async def create(**kwargs):
        calls.append(kwargs)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=50)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], usage=usage)

    return SimpleNamespace(messages=SimpleNamespace(create=create))


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(filer, "get_client", lambda: fake_client(answer(), seen))
    return seen


def test_tag_matches_existing_topic_in_another_spelling():
    assert tag_topic("fix it #new-job today", TOPICS) == ("New job", "new-job")


def test_tag_new_topic_is_spaced_and_capitalised():
    assert tag_topic("#side_project idea", TOPICS) == ("Side project", "side_project")


def test_no_tag():
    assert tag_topic("nothing to see", TOPICS) is None


def test_hash_in_url_fragment_or_after_word_is_not_a_tag():
    assert tag_topic("see https://x.dev/page#intro", TOPICS) is None
    assert tag_topic("issue#12 and C# and &#39; and ##x", TOPICS) is None
    assert tag_topic("call #1 now", TOPICS) is None


def test_messages_with_and_without_topics():
    msg = messages_for("hello", TOPICS)
    assert msg == [
        {
            "role": "user",
            "content": "Existing topics, with how many notes each holds: Homelab (3), "
            "New job (1)\n\n<note>\nhello\n</note>",
        }
    ]
    assert "(none yet)\n\n<note>" in messages_for("hello", {})[0]["content"]


def test_messages_list_projects_that_have_no_topic_yet():
    content = messages_for("hello", TOPICS, ["homelab", "Finance", "Kelsier"])[0]["content"]
    assert "New job (1)\nHis projects with no topic yet: Finance, Kelsier\n\n<note>" in content


def test_parse_takes_a_project_name_in_its_own_spelling():
    filing = parse_filing(answer(topic="finance"), TOPICS, ["Finance"])
    assert (filing.topic, filing.new_topic) == ("Finance", True)


def test_messages_cut_the_note_at_2000_characters():
    content = messages_for("a" * 2500, {})[0]["content"]
    assert "a" * 2000 + "\n</note>" in content
    assert "a" * 2001 not in content


def test_parse_fenced_json():
    filing = parse_filing(f"```json\n{answer()}\n```", TOPICS)
    assert (filing.topic, filing.new_topic, filing.kind, filing.by_tag) == (
        "Homelab",
        False,
        "idea",
        False,
    )


def test_parse_existing_topic_in_another_case():
    filing = parse_filing(answer(topic=" HOMELAB "), TOPICS)
    assert (filing.topic, filing.new_topic) == ("Homelab", False)


def test_parse_new_topic_ignores_model_flag():
    filing = parse_filing(answer(topic="Garden", new_topic=False), TOPICS)
    assert (filing.topic, filing.new_topic) == ("Garden", True)


@pytest.mark.parametrize("topic", ["", "-x", "x" * 41, "a;b", 5, None])
def test_parse_bad_topic(topic):
    with pytest.raises(FilerError):
        parse_filing(answer(topic=topic), TOPICS)


def test_parse_topic_with_slash_is_refused():
    with pytest.raises(FilerError, match="topic"):
        parse_filing(answer(topic="Home/lab"), TOPICS)


@pytest.mark.parametrize("raw", ["[1]", "nope", '"x"'])
def test_parse_non_object(raw):
    with pytest.raises(FilerError):
        parse_filing(raw, TOPICS)


@pytest.mark.parametrize("reason", ["", "  \n ", None, 3])
def test_parse_bad_reason(reason):
    with pytest.raises(FilerError):
        parse_filing(answer(reason=reason), TOPICS)


def test_parse_reason_is_folded_and_cut():
    filing = parse_filing(answer(reason="Because\n  a  " + "b" * 300), TOPICS)
    assert filing.reason.startswith("Because a b")
    assert len(filing.reason) == 200


def test_parse_unknown_kind_is_none_and_kind_is_lowered():
    assert parse_filing(answer(kind="poem"), TOPICS).kind is None
    assert parse_filing(answer(kind="TODO"), TOPICS).kind == "todo"


async def test_tagged_note_makes_no_model_call(calls):
    filing, usage = await file_text("  buy #homelab disk ", TOPICS)
    assert calls == []
    assert usage is None
    assert (filing.topic, filing.new_topic, filing.kind, filing.by_tag) == (
        "Homelab",
        False,
        None,
        True,
    )
    assert filing.reason == "Because you typed #homelab."
    new, _ = await file_text("#garden plan", TOPICS)
    assert (new.topic, new.new_topic) == ("Garden", True)


async def test_untagged_note_calls_haiku_once(calls):
    filing, usage = await file_text("check the proxmox box", TOPICS)
    assert len(calls) == 1
    call = calls[0]
    assert call["model"] == settings.haiku_model
    assert call["max_tokens"] == 300
    assert call["output_config"] == {"format": filer.ANSWER_FORMAT}
    assert call["system"] == SYSTEM
    assert call["messages"] == messages_for("check the proxmox box", TOPICS)
    assert filing.topic == "Homelab"
    assert (usage.input_tokens, usage.output_tokens) == (1000, 50)
    assert usage.cost_usd is not None and usage.cost_usd > 0


async def test_answer_with_no_text_block_is_a_filer_error(monkeypatch):
    async def create(**kwargs):
        return SimpleNamespace(content=[], usage=None)

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(filer, "get_client", lambda: client)
    with pytest.raises(FilerError, match="no text"):
        await file_text("check the proxmox box", TOPICS)


async def test_empty_text(calls):
    with pytest.raises(ValueError, match="text is empty"):
        await file_text("  \n", TOPICS)
    assert calls == []


PNG = b"\x89PNG\r\n\x1a\nfake"
WEBP = b"RIFF\x00\x00\x00\x00WEBPfake"


@pytest.fixture
def images(monkeypatch):
    read = []

    async def fake_read(path):
        read.append(path)
        if "gone" in path:
            raise NotesError(404, f"no image at {path}")
        return (PNG, "image/png") if path.endswith(".png") else (WEBP, "image/webp")

    monkeypatch.setattr(filer, "read_image", fake_read)
    return read


def answered_with(monkeypatch, text):
    seen = []
    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(filer, "get_client", lambda: fake_client(text, seen))
    return seen


async def test_images_and_text_go_to_haiku_in_one_call(monkeypatch, images):
    calls = answered_with(monkeypatch, answer(image_text=" MILK 2.49\nA till receipt. "))
    text = (
        "![](/attachments/2026-12/abc12345-1.webp)\ncheck the proxmox box\n"
        "![x](attachments/2026-12/abc12345-2.png)\n"
    )
    filing, _ = await file_text(text, TOPICS)
    assert len(calls) == 1
    assert calls[0]["max_tokens"] == 1200
    blocks = calls[0]["messages"][0]["content"]
    assert blocks[:2] == [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/webp",
                "data": base64.standard_b64encode(WEBP).decode("ascii"),
            },
        },
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.standard_b64encode(PNG).decode("ascii"),
            },
        },
    ]
    assert blocks[2]["type"] == "text"
    assert "attachments/" not in blocks[2]["text"]
    assert "<note>\ncheck the proxmox box\n</note>" in blocks[2]["text"]
    assert filing.image_text == "MILK 2.49\nA till receipt."


async def test_an_image_only_note_is_filed_from_its_images(monkeypatch, images):
    calls = answered_with(monkeypatch, answer(image_text="x" * 2500))
    filing, _ = await file_text("![](/attachments/2026-12/abc12345-1.webp)\n", TOPICS)
    assert len(calls) == 1
    assert calls[0]["messages"][0]["content"][-1]["text"].endswith("<note>\n\n</note>")
    assert filing.image_text == "x" * 2000


async def test_only_the_first_four_images_are_read(monkeypatch, images):
    calls = answered_with(monkeypatch, answer())
    text = "\n".join(f"![](/attachments/2026-12/abc12345-{n}.webp)" for n in range(1, 7))
    await file_text(text, TOPICS)
    assert images == [f"attachments/2026-12/abc12345-{n}.webp" for n in range(1, 5)]
    assert len(calls[0]["messages"][0]["content"]) == 5


async def test_a_failed_image_read_files_on_the_text_alone(monkeypatch, images):
    calls = answered_with(monkeypatch, answer(image_text="made up"))
    text = (
        "![](/attachments/2026-12/abc12345-1.webp)\n![](/attachments/2026-12/gone1234-1.jpg)\nmilk"
    )
    filing, _ = await file_text(text, TOPICS)
    assert calls[0]["max_tokens"] == 300
    assert calls[0]["messages"] == messages_for("milk", TOPICS)
    assert filing.image_text == ""


async def test_an_image_only_note_whose_image_cannot_be_read_is_not_filed(calls, images):
    with pytest.raises(NothingToFile):
        await file_text("![](/attachments/2026-12/gone1234-1.jpg)", TOPICS)
    assert calls == []


async def test_a_text_only_note_never_keeps_image_text(monkeypatch):
    answered_with(monkeypatch, answer(image_text="invented"))
    filing, _ = await file_text("check the proxmox box", TOPICS)
    assert filing.image_text == ""


async def test_a_tagged_note_with_an_image_files_by_tag_and_reads_no_image(calls, images):
    filing, usage = await file_text("![](/attachments/2026-12/abc12345-1.webp)\n#homelab", TOPICS)
    assert (filing.topic, filing.by_tag, usage) == ("Homelab", True, None)
    assert (calls, images) == ([], [])


PICTURE = "![](/attachments/2026-12/abc12345-1.webp)"
CUT = SimpleNamespace(stop_reason="max_tokens", text='{"topic": "Homelab", "image_text": "MILK')


def scripted(monkeypatch, replies):
    """Each call takes the next reply: answer text, CUT, or an exception to raise."""
    seen = []
    queue = list(replies)

    async def create(**kwargs):
        seen.append(kwargs)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        stop, text = (reply.stop_reason, reply.text) if reply is CUT else ("end_turn", reply)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=50)
        content = [SimpleNamespace(type="text", text=text)]
        return SimpleNamespace(content=content, usage=usage, stop_reason=stop)

    monkeypatch.setattr(settings, "llm_cost_tracking", False)
    monkeypatch.setattr(
        filer, "get_client", lambda: SimpleNamespace(messages=SimpleNamespace(create=create))
    )
    return seen


def bad_request():
    request = httpx.Request("POST", "https://api.anthropic.com")
    response = httpx.Response(400, request=request)
    return anthropic.BadRequestError("image too large", response=response, body=None)


def has_images(call) -> bool:
    return isinstance(call["messages"][0]["content"], list)


async def test_a_refused_image_call_files_on_the_text_alone(monkeypatch, images):
    calls = scripted(monkeypatch, [bad_request(), answer(image_text="invented")])
    filing, usage = await file_text(f"{PICTURE}\nmilk", TOPICS)
    assert [has_images(c) for c in calls] == [True, False]
    assert calls[1]["max_tokens"] == 300
    assert (filing.topic, filing.image_text) == ("Homelab", "")
    assert usage.input_tokens == 1000


async def test_a_refused_image_only_note_is_nothing_to_file(monkeypatch, images):
    calls = scripted(monkeypatch, [bad_request()])
    with pytest.raises(NothingToFile):
        await file_text(PICTURE, TOPICS)
    assert len(calls) == 1


async def test_a_cut_off_answer_retries_once_with_more_room(monkeypatch, images):
    calls = scripted(monkeypatch, [CUT, answer(image_text="MILK 2.49")])
    filing, usage = await file_text(PICTURE, TOPICS)
    assert [c["max_tokens"] for c in calls] == [1200, 2500]
    assert all(has_images(c) for c in calls)
    assert filing.image_text == "MILK 2.49"
    assert (usage.input_tokens, usage.output_tokens) == (2000, 100)


async def test_an_unreadable_image_answer_retries_once_with_more_room(monkeypatch, images):
    calls = scripted(monkeypatch, ["not json", answer(image_text="MILK 2.49")])
    filing, _ = await file_text(PICTURE, TOPICS)
    assert [c["max_tokens"] for c in calls] == [1200, 2500]
    assert filing.image_text == "MILK 2.49"


async def test_two_cut_off_answers_file_on_the_text_alone(monkeypatch, images):
    calls = scripted(monkeypatch, [CUT, CUT, answer(image_text="invented")])
    filing, usage = await file_text(f"{PICTURE}\nmilk", TOPICS)
    assert [(c["max_tokens"], has_images(c)) for c in calls] == [
        (1200, True),
        (2500, True),
        (300, False),
    ]
    assert filing.image_text == ""
    assert usage.input_tokens == 3000


async def test_two_cut_off_answers_on_an_image_only_note_report_the_images_unread(
    monkeypatch, images
):
    calls = scripted(monkeypatch, [CUT, CUT])
    unread = []
    with pytest.raises(NothingToFile):
        await file_text(PICTURE, TOPICS, on_images_unread=lambda: unread.append(True))
    assert (len(calls), unread) == (2, [True])


async def test_without_images_an_image_only_note_makes_no_call_at_all(monkeypatch, images):
    calls = scripted(monkeypatch, [])
    with pytest.raises(NothingToFile):
        await file_text(PICTURE, TOPICS, use_images=False)
    assert (calls, images) == ([], [])


@pytest.mark.parametrize("status", [401, 403, 404, 413, 422])
async def test_any_other_4xx_on_the_image_call_falls_back_to_the_text(monkeypatch, images, status):
    request = httpx.Request("POST", "https://api.anthropic.com")
    refused = anthropic.APIStatusError(
        "refused", response=httpx.Response(status, request=request), body=None
    )
    calls = scripted(monkeypatch, [refused, answer()])
    filing, _ = await file_text(f"{PICTURE}\nmilk", TOPICS)
    assert [has_images(c) for c in calls] == [True, False]
    assert filing.image_text == ""


@pytest.mark.parametrize("status", [429, 500, 529])
async def test_a_429_or_5xx_on_the_image_call_is_raised(monkeypatch, images, status):
    request = httpx.Request("POST", "https://api.anthropic.com")
    down = anthropic.APIStatusError(
        "down", response=httpx.Response(status, request=request), body=None
    )
    unread = []
    scripted(monkeypatch, [down])
    with pytest.raises(anthropic.APIStatusError):
        await file_text(f"{PICTURE}\nmilk", TOPICS, on_images_unread=lambda: unread.append(1))
    assert unread == []


async def test_a_cut_off_text_answer_is_a_filer_error(monkeypatch):
    scripted(monkeypatch, [CUT])
    with pytest.raises(FilerError, match="cut off"):
        await file_text("milk", TOPICS)


async def test_an_image_over_3_7_mb_is_skipped(monkeypatch):
    async def fake_read(path):
        size = 3_700_001 if path.endswith("-1.webp") else 10
        return b"x" * size, "image/webp"

    monkeypatch.setattr(filer, "read_image", fake_read)
    text = f"{PICTURE}\n![](/attachments/2026-12/abc12345-2.webp)"
    assert await filer.read_images(filer.image_paths(text)) == [(b"x" * 10, "image/webp")]
