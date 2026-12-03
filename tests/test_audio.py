import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers import audio
from app.routers.audio import PrimaryCooloff, primary_timeout_seconds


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
    monkeypatch.setattr(audio, "primary_cooloff", PrimaryCooloff(clock=fake))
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


def test_synthesize_speech_fish_audio_missing_key_returns_503(client, monkeypatch):
    """Proves Fish Audio requests fail cleanly when no API key is configured."""
    monkeypatch.setattr(settings, "fish_audio_api_key", "")
    resp = client.post("/audio/speech", json={"text": "Hello", "engine": "fish"})
    assert resp.status_code == 503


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
