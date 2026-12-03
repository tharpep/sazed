import asyncio
import gc
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers import audio
from app.routers.audio import (
    FISH_TTS_URL,
    Cooloff,
    FishSlots,
    ReplyEngines,
    primary_timeout_seconds,
)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(
        audio, "primary_cooloff", Cooloff("stt primary", "stt_primary_cooloff_seconds", fake)
    )
    monkeypatch.setattr(audio, "fish_rest", Cooloff("fish tts", "fish_rest_seconds", fake))
    monkeypatch.setattr(audio, "fish_slots", FishSlots())
    monkeypatch.setattr(audio, "reply_engines", ReplyEngines(clock=fake))
    return fake


def test_list_voices_returns_engines_and_defaults(client):
    """Proves the voices endpoint exposes the supported engines and default voice."""
    resp = client.get("/audio/voices")
    assert resp.status_code == 200
    data = resp.json()
    assert "kokoro" in data["engines"]
    assert "fish" in data["engines"]
    assert data["default_engine"] == "kokoro"
    assert len(data["kokoro_voices"]) > 0


def test_synthesize_speech_rejects_empty_text(client):
    """Proves synthesis rejects whitespace or empty input."""
    resp = client.post("/audio/speech", json={"text": "   "})
    assert resp.status_code == 400


def test_synthesize_speech_fish_without_key_speaks_with_kokoro(client, monkeypatch):
    """Proves a Fish request with no API key configured is answered by Kokoro, never Fish."""
    monkeypatch.setattr(settings, "fish_audio_api_key", "")
    fake = _fake_tts(monkeypatch, fish=lambda: _TtsResponse(chunks=(b"fish",)))
    resp = client.post("/audio/speech", json={"text": "Hello", "engine": "fish"})
    assert resp.status_code == 200
    assert resp.headers["x-tts-engine"] == "kokoro"
    assert fake.urls() == [KOKORO_URL]


@pytest.mark.asyncio
async def test_synthesize_speech_kokoro_streaming_success(client, monkeypatch):
    """Proves Kokoro synthesis streams bytes from the upstream endpoint."""
    class MockStreamResponse:
        status_code = 200

        async def aiter_bytes(self, chunk_size=4096):
            yield b"fake_mp3_chunk_1"
            yield b"fake_mp3_chunk_2"

        async def aclose(self):
            pass

    async def mock_send(self, req, stream=False):
        return MockStreamResponse()

    monkeypatch.setattr("app.routers.audio.get_client", lambda: type("C", (), {
        "build_request": lambda self, *args, **kwargs: None,
        "send": mock_send,
    })())
    resp = client.post("/audio/speech", json={"text": "Hello world", "engine": "kokoro"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/mpeg"
    assert resp.content == b"fake_mp3_chunk_1fake_mp3_chunk_2"


def test_synthesize_speech_upstream_error_raises_before_stream(client, monkeypatch):
    """Proves non-200 responses from upstream raise before streaming response starts."""
    class MockErrorResponse:
        status_code = 502

        async def aread(self):
            return b"Upstream gateway error"

        async def aclose(self):
            pass

    async def mock_send(self, req, stream=False):
        return MockErrorResponse()

    monkeypatch.setattr("app.routers.audio.get_client", lambda: type("C", (), {
        "build_request": lambda self, *args, **kwargs: None,
        "send": mock_send,
    })())
    resp = client.post("/audio/speech", json={"text": "Hello world", "engine": "kokoro"})
    assert resp.status_code == 502
    assert "Upstream gateway error" in resp.text


def test_transcribe_rejects_empty_file(client):
    """Proves transcription rejects empty audio uploads."""
    resp = client.post("/audio/transcribe", content=b"", headers={"content-type": "audio/wav"})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_transcribe_audio_success(client, monkeypatch):
    """Proves transcription returns extracted text from Whisper response."""
    class MockResponse:
        status_code = 200

        def json(self):
            return {"text": "Hello Sazed, check calendar."}

    async def mock_post(*args, **kwargs):
        return MockResponse()

    monkeypatch.setattr("app.routers.audio.get_client", lambda: type("C", (), {
        "post": mock_post,
    })())
    resp = client.post(
        "/audio/transcribe", content=b"dummy_audio_bytes", headers={"content-type": "audio/wav"}
    )
    assert resp.status_code == 200
    assert resp.json() == {"text": "Hello Sazed, check calendar."}


PARAKEET_URL = "http://parakeet.test/v1"
PARAKEET_MODEL = "istupakov/parakeet-tdt-0.6b-v2-onnx"
PRIMARY_ENDPOINT = f"{PARAKEET_URL}/audio/transcriptions"
AUDIO = b"RIFF....WAVE"
NOT_JSON = object()


class _SttResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.body = body
        self.text = str(body)

    def json(self):
        if self.body is NOT_JSON:
            raise ValueError("not json")
        return self.body


def _said(text):
    return _SttResponse(200, {"text": f" {text} "})


def _record_posts(monkeypatch, answer):
    """Patch the client so each POST is recorded and answered by answer(url)."""
    calls = []

    async def mock_post(self, url, **kwargs):
        calls.append({"url": url, **kwargs})
        return answer(url)

    monkeypatch.setattr(
        "app.routers.audio.get_client", lambda: type("C", (), {"post": mock_post})()
    )
    return calls


def _primary_then_whisper(monkeypatch, primary_reply):
    monkeypatch.setattr(settings, "stt_primary_url", PARAKEET_URL)
    monkeypatch.setattr(settings, "stt_primary_model", PARAKEET_MODEL)

    def answer(url):
        if url == PRIMARY_ENDPOINT:
            if isinstance(primary_reply, Exception):
                raise primary_reply
            return primary_reply
        return _said("from whisper")

    return _record_posts(monkeypatch, answer)


def _transcribe(client):
    return client.post("/audio/transcribe", content=AUDIO, headers={"content-type": "audio/wav"})


def _assert_fell_back(resp, calls):
    assert resp.status_code == 200
    assert resp.json() == {"text": "from whisper"}
    assert [c["url"] for c in calls] == [
        PRIMARY_ENDPOINT,
        f"{settings.whisper_stt_url}/audio/transcriptions",
    ]
    assert calls[1]["files"]["file"][1] == AUDIO
    assert calls[1]["data"]["model"] == settings.whisper_stt_model


def test_transcribe_defaults_make_one_whisper_call(client, monkeypatch):
    """Proves the default settings send exactly one request, to Whisper, as before this change."""
    calls = _record_posts(monkeypatch, lambda url: _said("from whisper"))
    resp = _transcribe(client)
    assert resp.json() == {"text": "from whisper"}
    assert len(calls) == 1
    assert calls[0]["url"] == f"{settings.whisper_stt_url}/audio/transcriptions"
    assert calls[0]["data"] == {
        "model": "systran/faster-whisper-base.en",
        "prompt": settings.whisper_stt_prompt,
    }
    assert calls[0]["files"] == {"file": ("audio.wav", AUDIO, "audio/wav")}
    assert "timeout" not in calls[0]


def test_transcribe_primary_answers_without_whisper(client, monkeypatch):
    """Proves a working primary answers alone, with its model and the floor timeout."""
    calls = _primary_then_whisper(monkeypatch, _said("from parakeet"))
    resp = _transcribe(client)
    assert resp.json() == {"text": "from parakeet"}
    assert len(calls) == 1
    assert calls[0]["url"] == PRIMARY_ENDPOINT
    assert calls[0]["data"]["model"] == PARAKEET_MODEL
    assert calls[0]["timeout"] == settings.stt_primary_timeout_floor_seconds


def test_transcribe_primary_empty_transcript_is_an_answer(client, monkeypatch):
    """Proves an empty transcript from the primary is returned with no Whisper call."""
    calls = _primary_then_whisper(monkeypatch, _SttResponse(200, {"text": ""}))
    resp = _transcribe(client)
    assert resp.json() == {"text": ""}
    assert len(calls) == 1


def test_transcribe_primary_error_falls_back_to_whisper(client, monkeypatch):
    """Proves a non-200 from the primary is answered by Whisper with the same audio."""
    calls = _primary_then_whisper(monkeypatch, _SttResponse(500, "boom"))
    _assert_fell_back(_transcribe(client), calls)


def test_transcribe_primary_timeout_falls_back_to_whisper(client, monkeypatch):
    """Proves a primary timeout is answered by Whisper with the same audio."""
    calls = _primary_then_whisper(monkeypatch, httpx.ReadTimeout("slow"))
    _assert_fell_back(_transcribe(client), calls)


@pytest.mark.parametrize(
    "body", [NOT_JSON, ["a list"], {"text": None}, {"no_text": "x"}, "a string"]
)
def test_transcribe_primary_unusable_reply_falls_back_to_whisper(client, monkeypatch, body):
    """Proves a 200 from the primary without a string `text` field is answered by Whisper."""
    calls = _primary_then_whisper(monkeypatch, _SttResponse(200, body))
    _assert_fell_back(_transcribe(client), calls)


def test_primary_timeout_scales_with_clip_length():
    """Proves the timeout is 1 s per second of 16 kHz audio plus 3 s, within the 5 s floor and
    the 25 s cap."""
    assert settings.stt_primary_timeout_floor_seconds == 5.0
    assert primary_timeout_seconds(44) == 5.0
    assert primary_timeout_seconds(44 + 3 * 32000) == pytest.approx(6.0)
    assert primary_timeout_seconds(44 + 16 * 32000) == pytest.approx(19.0)
    assert primary_timeout_seconds(44 + 30 * 32000) == 25.0


def test_cooloff_default_is_five_minutes():
    """Proves the cool-off after a primary timeout defaults to 300 s."""
    assert settings.stt_primary_cooloff_seconds == 300.0


WHISPER_ENDPOINT = f"{settings.whisper_stt_url}/audio/transcriptions"


def test_primary_timeout_skips_primary_during_cooloff(client, monkeypatch, clock):
    """Proves a primary timeout sends the next calls straight to Whisper until the cool-off ends."""
    calls = _primary_then_whisper(monkeypatch, httpx.ReadTimeout("slow"))
    _assert_fell_back(_transcribe(client), calls)
    calls.clear()
    clock.now += settings.stt_primary_cooloff_seconds - 1
    resp = _transcribe(client)
    assert resp.json() == {"text": "from whisper"}
    assert [c["url"] for c in calls] == [WHISPER_ENDPOINT]


def test_primary_tried_again_after_cooloff(client, monkeypatch, clock):
    """Proves the primary is called again once the cool-off has passed."""
    _primary_then_whisper(monkeypatch, httpx.ReadTimeout("slow"))
    _transcribe(client)
    clock.now += settings.stt_primary_cooloff_seconds
    calls = _primary_then_whisper(monkeypatch, _said("from parakeet"))
    resp = _transcribe(client)
    assert resp.json() == {"text": "from parakeet"}
    assert [c["url"] for c in calls] == [PRIMARY_ENDPOINT]


@pytest.mark.parametrize(
    "reply", [httpx.ConnectError("refused"), _SttResponse(500, "boom"), _SttResponse(200, NOT_JSON)]
)
def test_fast_failure_does_not_start_cooloff(client, monkeypatch, reply):
    """Proves a refused connection, non-200 or bad reply leaves the primary in use next call."""
    calls = _primary_then_whisper(monkeypatch, reply)
    _transcribe(client)
    calls.clear()
    _transcribe(client)
    assert [c["url"] for c in calls] == [PRIMARY_ENDPOINT, WHISPER_ENDPOINT]


KOKORO_URL = f"{settings.kokoro_tts_url}/audio/speech"


class _TtsResponse:
    def __init__(self, status_code=200, chunks=(b"audio",), body=b"", delay=0.0, on_close=None):
        self.status_code = status_code
        self.chunks = chunks
        self.body = body
        self.delay = delay
        self.on_close = on_close

    async def aread(self):
        return self.body

    async def aiter_bytes(self, chunk_size=4096):
        if self.delay:
            await asyncio.sleep(self.delay)
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        if self.on_close is not None:
            self.on_close()
            self.on_close = None


class _FakeTts:
    def __init__(self, fish, kokoro):
        self.fish = fish
        self.kokoro = kokoro
        self.requests = []

    def urls(self):
        return [r.url for r in self.requests]

    def build_request(self, method, url, json=None, headers=None):
        return SimpleNamespace(url=url, json=json, headers=headers)

    async def send(self, req, stream=False):
        self.requests.append(req)
        reply = (self.fish if req.url == FISH_TTS_URL else self.kokoro)()
        if isinstance(reply, Exception):
            raise reply
        return reply


def _fake_tts(monkeypatch, fish, kokoro=lambda: _TtsResponse(chunks=(b"kokoro",))):
    fake = _FakeTts(fish, kokoro)
    monkeypatch.setattr("app.routers.audio.get_client", lambda: fake)
    return fake


@pytest.fixture
def fish_key(monkeypatch):
    monkeypatch.setattr(settings, "fish_audio_api_key", "test-key")


def _speak(client, reply_id=None):
    body = {"text": "Hello there.", "engine": "fish", "voice": "fish-ref"}
    if reply_id:
        body["reply_id"] = reply_id
    return client.post("/audio/speech", json=body)


def _spoke_with(resp, engine):
    assert resp.status_code == 200
    assert resp.headers["x-tts-engine"] == engine
    assert resp.content == engine.encode()


def test_fish_settings_defaults():
    """Proves Fish keeps drama-3, defaults to balanced latency (never normal), rests 300 s and
    caps at the pay-as-you-go limit of 5."""
    assert settings.fish_tts_model == "drama-3"
    assert settings.fish_tts_latency == "balanced"
    assert settings.fish_rest_seconds == 300.0
    assert settings.fish_first_byte_timeout_seconds == 1.5
    assert settings.fish_slot_wait_seconds == 1.0
    assert settings.fish_max_concurrent == 5


def test_fish_ok_speaks_with_fish(client, monkeypatch, fish_key):
    """Proves a healthy Fish answers alone, with the model header, latency and voice it was set."""
    fake = _fake_tts(monkeypatch, fish=lambda: _TtsResponse(chunks=(b"fi", b"sh")))
    _spoke_with(_speak(client), "fish")
    assert fake.urls() == [FISH_TTS_URL]
    req = fake.requests[0]
    assert req.headers["model"] == "drama-3"
    assert req.json["latency"] == "balanced"
    assert req.json["reference_id"] == "fish-ref"


@pytest.mark.parametrize(
    "fish_reply",
    [
        _TtsResponse(status_code=500, body=b"boom"),
        _TtsResponse(status_code=429, body=b"too many"),
        httpx.ConnectError("refused"),
        _TtsResponse(chunks=()),
    ],
    ids=["5xx", "429", "unreachable", "empty"],
)
def test_fish_failure_falls_back_to_kokoro(client, monkeypatch, fish_key, fish_reply):
    """Proves a Fish error, 429, refused connection or empty body is answered by Kokoro in the
    same request, with the default Kokoro voice."""
    fake = _fake_tts(monkeypatch, fish=lambda: fish_reply)
    _spoke_with(_speak(client), "kokoro")
    assert fake.urls() == [FISH_TTS_URL, KOKORO_URL]
    assert fake.requests[1].json["voice"] == settings.default_tts_voice


def test_fish_slow_start_falls_back_to_kokoro(client, monkeypatch, fish_key):
    """Proves Fish with no first byte inside the timeout is dropped for Kokoro."""
    monkeypatch.setattr(settings, "fish_first_byte_timeout_seconds", 0.05)
    closed = []
    fake = _fake_tts(
        monkeypatch,
        fish=lambda: _TtsResponse(chunks=(b"fish",), delay=1.0, on_close=lambda: closed.append(1)),
    )
    _spoke_with(_speak(client), "kokoro")
    assert fake.urls() == [FISH_TTS_URL, KOKORO_URL]
    assert closed == [1]


def test_fish_rests_after_failure_then_returns(client, monkeypatch, fish_key, clock):
    """Proves a failed Fish is skipped for fish_rest_seconds and tried again after."""
    fake = _fake_tts(monkeypatch, fish=lambda: _TtsResponse(status_code=503))
    _spoke_with(_speak(client), "kokoro")
    fake.requests.clear()
    clock.now += settings.fish_rest_seconds - 1
    _spoke_with(_speak(client), "kokoro")
    assert fake.urls() == [KOKORO_URL]
    fake.requests.clear()
    clock.now += 1
    fake.fish = lambda: _TtsResponse(chunks=(b"fish",))
    _spoke_with(_speak(client), "fish")
    assert fake.urls() == [FISH_TTS_URL]


def test_reply_that_fell_back_stays_on_kokoro(client, monkeypatch, fish_key):
    """Proves later sentences of a reply that fell back go to Kokoro with no Fish call, even
    with Fish healthy again, while a new reply tries Fish."""
    monkeypatch.setattr(settings, "fish_rest_seconds", 0.0)
    fake = _fake_tts(monkeypatch, fish=lambda: _TtsResponse(status_code=500))
    _spoke_with(_speak(client, "reply-1"), "kokoro")
    fake.fish = lambda: _TtsResponse(chunks=(b"fish",))
    fake.requests.clear()
    _spoke_with(_speak(client, "reply-1"), "kokoro")
    _spoke_with(_speak(client, "reply-1"), "kokoro")
    assert fake.urls() == [KOKORO_URL, KOKORO_URL]
    fake.requests.clear()
    _spoke_with(_speak(client, "reply-2"), "fish")
    _spoke_with(_speak(client, "reply-2"), "fish")
    assert fake.urls() == [FISH_TTS_URL, FISH_TTS_URL]


def _async_client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _body(reply_id):
    return {"text": "Hi.", "engine": "fish", "voice": "fish-ref", "reply_id": reply_id}


async def test_follower_sentence_waits_for_the_first_to_decide(monkeypatch, fish_key):
    """Proves a sentence sent while the reply's first is still on a slow Fish waits, then follows
    it to Kokoro instead of starting on Fish."""
    monkeypatch.setattr(settings, "fish_first_byte_timeout_seconds", 0.1)
    monkeypatch.setattr(settings, "fish_rest_seconds", 0.0)
    fake = _fake_tts(monkeypatch, fish=lambda: _TtsResponse(chunks=(b"fish",), delay=1.0))
    async with _async_client() as ac:

        async def second():
            await asyncio.sleep(0.02)
            return await ac.post("/audio/speech", json=_body("r"))

        first, later = await asyncio.gather(ac.post("/audio/speech", json=_body("r")), second())
    _spoke_with(first, "kokoro")
    _spoke_with(later, "kokoro")
    assert fake.urls() == [FISH_TTS_URL, KOKORO_URL, KOKORO_URL]


async def test_fish_concurrency_is_capped(monkeypatch, fish_key):
    """Proves no more than fish_max_concurrent Fish requests are open at once; the rest wait
    for a slot and still speak with Fish."""
    monkeypatch.setattr(settings, "fish_max_concurrent", 2)
    open_now = {"n": 0, "max": 0}

    def opened():
        open_now["n"] += 1
        open_now["max"] = max(open_now["max"], open_now["n"])
        return _TtsResponse(
            chunks=(b"fish",), delay=0.05, on_close=lambda: open_now.update(n=open_now["n"] - 1)
        )

    fake = _fake_tts(monkeypatch, fish=opened)
    async with _async_client() as ac:
        replies = await asyncio.gather(
            *(ac.post("/audio/speech", json=_body(f"r{i}")) for i in range(5))
        )
    for resp in replies:
        _spoke_with(resp, "fish")
    assert fake.urls() == [FISH_TTS_URL] * 5
    assert open_now["max"] == 2


def test_kokoro_main_engine_never_calls_fish(client, monkeypatch, fish_key):
    """Proves Kokoro as the chosen engine speaks with the asked voice and never touches Fish."""
    fake = _fake_tts(monkeypatch, fish=lambda: _TtsResponse(chunks=(b"fish",)))
    resp = client.post(
        "/audio/speech", json={"text": "Hi.", "engine": "kokoro", "voice": "bf_emma"}
    )
    _spoke_with(resp, "kokoro")
    assert fake.urls() == [KOKORO_URL]
    assert fake.requests[0].json["voice"] == "bf_emma"


def test_both_engines_failing_names_both(client, monkeypatch, fish_key):
    """Proves a Fish failure followed by a Kokoro failure returns Kokoro's status and a detail
    naming both failures."""
    _fake_tts(
        monkeypatch,
        fish=lambda: _TtsResponse(status_code=500, body=b"fish down"),
        kokoro=lambda: httpx.ConnectError("refused"),
    )
    resp = _speak(client)
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert "Fish Audio failed (status 500: fish down)" in detail
    assert "Kokoro TTS failed" in detail


def test_bad_request_falls_back_without_resting_fish(client, monkeypatch, fish_key):
    """Proves a Fish 400 for a bad voice sends that reply to Kokoro but leaves Fish in use for
    the next reply with a good voice."""

    def fish():
        req = fake.requests[-1]
        if req.json["reference_id"] == "deleted-voice":
            return _TtsResponse(status_code=400, body=b"reference not found")
        return _TtsResponse(chunks=(b"fish",))

    fake = _fake_tts(monkeypatch, fish=fish)
    bad = {"text": "Hi.", "engine": "fish", "voice": "deleted-voice", "reply_id": "a"}
    _spoke_with(client.post("/audio/speech", json=bad), "kokoro")
    _spoke_with(client.post("/audio/speech", json=bad), "kokoro")
    fake.requests.clear()
    _spoke_with(_speak(client, "b"), "fish")
    assert fake.urls() == [FISH_TTS_URL]


class _BufferingResponse(_TtsResponse):
    """Like httpx: a chunk_size holds bytes back until that many arrive or the stream ends."""

    async def aiter_bytes(self, chunk_size=None):
        if chunk_size is not None and chunk_size > len(self.chunks[0]):
            await asyncio.sleep(5)
        for chunk in self.chunks:
            yield chunk


def test_small_first_chunk_counts_as_started(client, monkeypatch, fish_key):
    """Proves 100 bytes arriving at once count as Fish's first byte."""
    monkeypatch.setattr(settings, "fish_first_byte_timeout_seconds", 0.2)
    fake = _fake_tts(monkeypatch, fish=lambda: _BufferingResponse(chunks=(b"f" * 100,)))
    resp = _speak(client)
    assert resp.headers["x-tts-engine"] == "fish"
    assert fake.urls() == [FISH_TTS_URL]


def test_reply_on_fish_keeps_fish_while_another_reply_rests_it(client, monkeypatch, fish_key):
    """Proves a reply that started on Fish keeps using Fish after another reply's failure rests
    it, a new reply skips the resting Fish, and the Fish reply moves to Kokoro for good only
    when one of its own sentences fails."""
    fake = _fake_tts(monkeypatch, fish=lambda: _TtsResponse(chunks=(b"fish",)))
    _spoke_with(_speak(client, "a"), "fish")
    fake.fish = lambda: _TtsResponse(status_code=503)
    _spoke_with(_speak(client, "b"), "kokoro")
    fake.fish = lambda: _TtsResponse(chunks=(b"fish",))
    fake.requests.clear()
    _spoke_with(_speak(client, "a"), "fish")
    _spoke_with(_speak(client, "c"), "kokoro")
    assert fake.urls() == [FISH_TTS_URL, KOKORO_URL]
    fake.fish = lambda: _TtsResponse(status_code=500)
    _spoke_with(_speak(client, "a"), "kokoro")
    fake.fish = lambda: _TtsResponse(chunks=(b"fish",))
    fake.requests.clear()
    _spoke_with(_speak(client, "a"), "kokoro")
    assert fake.urls() == [KOKORO_URL]


async def test_no_free_slot_in_time_goes_to_kokoro_without_rest(monkeypatch, fish_key):
    """Proves a request that finds every Fish slot held past fish_slot_wait_seconds speaks with
    Kokoro, and Fish is used again once a slot frees."""
    monkeypatch.setattr(settings, "fish_max_concurrent", 1)
    monkeypatch.setattr(settings, "fish_slot_wait_seconds", 0.05)
    fake = _fake_tts(monkeypatch, fish=lambda: _TtsResponse(chunks=(b"fish",)))
    slots = audio.fish_slots.get()
    await slots.acquire()
    async with _async_client() as ac:
        _spoke_with(await ac.post("/audio/speech", json=_body("held")), "kokoro")
        assert fake.urls() == [KOKORO_URL]
        slots.release()
        _spoke_with(await ac.post("/audio/speech", json=_body("free")), "fish")


async def _disconnect_after_first_chunk(asgi_app, body: bytes) -> None:
    """Drive the ASGI app as uvicorn does (spec 2.3) and leave once the first audio arrives."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/audio/speech",
        "raw_path": b"/audio/speech",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("test", 1),
        "server": ("test", 80),
    }
    got_audio = asyncio.Event()
    asked = False

    async def receive():
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": body, "more_body": False}
        await got_audio.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            got_audio.set()
            await asyncio.sleep(0.2)

    await asyncio.wait_for(asgi_app(scope, receive, send), timeout=5)


async def test_client_disconnect_frees_fish_slot_and_upstream(monkeypatch, fish_key):
    """Proves a client that leaves mid-stream frees its Fish slot and closes the upstream
    response as the request ends, with the garbage collector off."""
    from fastapi import FastAPI

    monkeypatch.setattr(settings, "fish_max_concurrent", 2)
    closed = []
    _fake_tts(
        monkeypatch,
        fish=lambda: _TtsResponse(
            chunks=(b"f" * 100, b"rest"), delay=0.0, on_close=lambda: closed.append(1)
        ),
    )

    async def slow_tail(self, chunk_size=None):
        yield self.chunks[0]
        await asyncio.sleep(30)
        yield self.chunks[1]

    monkeypatch.setattr(_TtsResponse, "aiter_bytes", slow_tail)
    sazed = FastAPI()
    sazed.include_router(audio.router, prefix="/audio")
    body = json.dumps(_body("leaving")).encode()
    gc.disable()
    try:
        await _disconnect_after_first_chunk(sazed, body)
        await _disconnect_after_first_chunk(sazed, json.dumps(_body("leaving-2")).encode())
        assert audio.fish_slots.get()._value == 2
        assert closed == [1, 1]
    finally:
        gc.enable()
