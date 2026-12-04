import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Literal

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.http_client import get_client

logger = logging.getLogger(__name__)

router = APIRouter()


FISH_TTS_URL = "https://api.fish.audio/v1/tts"
ENGINE_HEADER = "X-TTS-Engine"
# A reply's sentences arrive within seconds of each other; ten minutes outlives any reply.
REPLY_TTL_SECONDS = 600.0


class SpeechRequest(BaseModel):
    text: str
    voice: str | None = None
    engine: Literal["kokoro", "fish"] | None = None
    format: str = "mp3"
    # One id per spoken reply, sent with every sentence, so the whole reply stays on one engine.
    reply_id: str | None = Field(default=None, max_length=64)


class TranscribeResponse(BaseModel):
    text: str


class Cooloff:
    """Skips an engine that failed until its settings field's seconds have passed."""

    def __init__(self, label: str, seconds_field: str, clock: Callable[[], float] = time.monotonic):
        self._label = label
        self._seconds_field = seconds_field
        self._clock = clock
        self._until: float | None = None

    def skip(self) -> bool:
        if self._until is None:
            return False
        if self._clock() < self._until:
            return True
        self._until = None
        logger.info("%s rest over, trying it again", self._label)
        return False

    def start(self) -> None:
        seconds = getattr(settings, self._seconds_field)
        self._until = self._clock() + seconds
        logger.warning("%s failed, resting it for %d s", self._label, seconds)


class _Reply:
    def __init__(self, seen_at: float):
        self.seen_at = seen_at
        self.engine: str | None = None
        self.decided = asyncio.Event()

    def settle(self, engine: str) -> None:
        # Kokoro is final: a sentence still finishing on Fish never moves the reply back.
        if self.engine != "kokoro":
            self.engine = engine
        self.decided.set()


class ReplyEngines:
    """Remembers which engine each reply speaks with; the first sentence decides."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._replies: dict[str, _Reply] = {}

    def claim(self, reply_id: str) -> tuple[_Reply, bool]:
        now = self._clock()
        for key in [k for k, r in self._replies.items() if now - r.seen_at > REPLY_TTL_SECONDS]:
            del self._replies[key]
        reply = self._replies.get(reply_id)
        if reply is not None:
            reply.seen_at = now
            return reply, False
        reply = self._replies[reply_id] = _Reply(now)
        return reply, True


class FishSlots:
    """Caps concurrent Fish requests at fish_max_concurrent; a request waits for a free slot."""

    def __init__(self):
        self._sem: asyncio.Semaphore | None = None

    def get(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(settings.fish_max_concurrent)
        return self._sem


fish_rest = Cooloff("fish tts", "fish_rest_seconds")
fish_slots = FishSlots()
reply_engines = ReplyEngines()


class FishFailed(Exception):
    def __init__(self, reason: str, unwell: bool):
        super().__init__(reason)
        # Only a Fish that is unwell (5xx, 429, timeout, no connection) rests for other replies;
        # a 4xx such as a bad voice id is this request's fault.
        self.unwell = unwell


# Bounds the upstream close when a client leaves, so a stuck socket cannot hold the response.
CLOSE_TIMEOUT_SECONDS = 2.0


class _ClosingStreamingResponse(StreamingResponse):
    # When the client disconnects, Starlette cancels the send loop and leaves the body generator
    # suspended at its yield (or never started), so a finally inside it would wait for the
    # garbage collector. Cleaning up here frees the Fish slot and upstream as the response ends.
    def __init__(self, content, on_close: Callable[[], Awaitable[None]], **kwargs):
        super().__init__(content, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS, shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    await self._on_close()


def _audio_response(
    resp: httpx.Response,
    chunks: AsyncIterator[bytes],
    first: bytes,
    media_type: str,
    engine: str,
    release: Callable[[], None] | None = None,
) -> StreamingResponse:
    closed = False

    async def _close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            if release is not None:
                release()
        finally:
            await resp.aclose()

    async def _body_stream() -> AsyncIterator[bytes]:
        try:
            if first:
                yield first
            async for chunk in chunks:
                yield chunk
        finally:
            await _close()

    return _ClosingStreamingResponse(
        _body_stream(), on_close=_close, media_type=media_type, headers={ENGINE_HEADER: engine}
    )


async def _stream_tts_response(
    url: str,
    payload: dict,
    headers: dict | None,
    media_type: str,
    service_name: str,
    engine: str,
) -> StreamingResponse:
    client = get_client()
    req = client.build_request("POST", url, json=payload, headers=headers)
    try:
        resp = await client.send(req, stream=True)
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail=f"{service_name} service timed out")
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502, detail=f"{service_name} service unreachable: {exc}"
        )

    if resp.status_code != 200:
        body = await resp.aread()
        await resp.aclose()
        raise HTTPException(status_code=resp.status_code, detail=body.decode(errors="ignore"))

    return _audio_response(resp, resp.aiter_bytes(), b"", media_type, engine)


async def _kokoro(text: str, voice: str, fmt: str, media_type: str) -> StreamingResponse:
    payload = {"model": "kokoro", "voice": voice, "input": text, "response_format": fmt}
    url = f"{settings.kokoro_tts_url}/audio/speech"
    return await _stream_tts_response(url, payload, None, media_type, "Kokoro TTS", "kokoro")


async def _fish_first_chunk(
    req: httpx.Request,
) -> tuple[httpx.Response, AsyncIterator[bytes], bytes]:
    client = get_client()
    resp = await client.send(req, stream=True)
    try:
        if resp.status_code != 200:
            body = (await resp.aread()).decode(errors="ignore")[:200]
            unwell = resp.status_code >= 500 or resp.status_code == 429
            raise FishFailed(f"status {resp.status_code}: {body}", unwell=unwell)
        # No chunk_size: the first bytes count as a start whatever their size.
        chunks = resp.aiter_bytes()
        async for first in chunks:
            if first:
                return resp, chunks, first
        raise FishFailed("empty body", unwell=True)
    except BaseException:
        await resp.aclose()
        raise


async def _fish(body: SpeechRequest, media_type: str) -> StreamingResponse:
    headers = {
        "Authorization": f"Bearer {settings.fish_audio_api_key}",
        "Content-Type": "application/json",
        "model": settings.fish_tts_model,
    }
    payload = {
        "text": body.text,
        "reference_id": body.voice if body.voice else None,
        "format": body.format,
        "streaming": True,
        "latency": settings.fish_tts_latency,
    }
    slots = fish_slots.get()
    try:
        await asyncio.wait_for(slots.acquire(), timeout=settings.fish_slot_wait_seconds)
    except TimeoutError as exc:
        raise FishFailed(
            f"no free Fish slot in {settings.fish_slot_wait_seconds} s", unwell=False
        ) from exc
    # The first-byte clock starts once a slot is held, so waiting behind the cap is not a slow Fish.
    req = get_client().build_request("POST", FISH_TTS_URL, json=payload, headers=headers)
    try:
        resp, chunks, first = await asyncio.wait_for(
            _fish_first_chunk(req), timeout=settings.fish_first_byte_timeout_seconds
        )
    except BaseException as exc:
        slots.release()
        if isinstance(exc, TimeoutError):
            raise FishFailed(
                f"no first byte in {settings.fish_first_byte_timeout_seconds} s", unwell=True
            ) from exc
        if isinstance(exc, httpx.RequestError):
            raise FishFailed(type(exc).__name__, unwell=True) from exc
        raise
    return _audio_response(resp, chunks, first, media_type, "fish", release=slots.release)


async def _fish_then_kokoro(body: SpeechRequest, media_type: str) -> StreamingResponse:
    reply, leads = reply_engines.claim(body.reply_id) if body.reply_id else (None, False)
    try:
        if reply is not None and not leads:
            await reply.decided.wait()
        on_fish = reply is not None and reply.engine == "fish"
        if reply is not None and reply.engine == "kokoro":
            reason = "reply already on Kokoro"
        elif not settings.fish_audio_api_key:
            reason = "Fish Audio API key not configured"
        elif not on_fish and fish_rest.skip():
            # A reply already speaking with Fish keeps trying it; only a new reply skips a rest.
            reason = "Fish resting"
        else:
            try:
                response = await _fish(body, media_type)
            except FishFailed as exc:
                reason = str(exc)
                if exc.unwell:
                    fish_rest.start()
            else:
                if reply is not None:
                    reply.settle("fish")
                return response
        if reply is not None:
            reply.settle("kokoro")
    finally:
        if reply is not None and leads and not reply.decided.is_set():
            reply.settle("kokoro")

    logger.warning("tts falling back to kokoro: %s", reason)
    # A Fish voice is a Fish reference id, which Kokoro does not know.
    try:
        return await _kokoro(body.text, settings.default_tts_voice, body.format, media_type)
    except HTTPException as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=f"Fish Audio failed ({reason}) and Kokoro TTS failed: {exc.detail}",
        )


@router.post("/speech")
async def synthesize_speech(body: SpeechRequest):
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty")

    engine = body.engine or settings.default_tts_engine
    media_type = "audio/mpeg" if body.format == "mp3" else "audio/wav"

    if engine == "kokoro":
        voice = body.voice or settings.default_tts_voice
        return await _kokoro(body.text, voice, body.format, media_type)

    if engine == "fish":
        return await _fish_then_kokoro(body, media_type)

    raise HTTPException(status_code=400, detail=f"Unsupported TTS engine: {engine}")


# The Display posts 16 kHz mono 16-bit WAV: 32000 bytes per second after the 44-byte header.
WAV_BYTES_PER_SECOND = 32000
# A timeout must mean "the engine is stuck", not "the host is busy": Parakeet takes ~0.2 s per
# second of audio idle on CT 100, but a busy host pushed a 16 s clip past 6.4 s. Whisper shares
# the host, so a timeout that fires while Parakeet is merely slow makes both engines crawl.
PRIMARY_SECONDS_PER_AUDIO_SECOND = 1.0
PRIMARY_TIMEOUT_HEADROOM_SECONDS = 3.0
PRIMARY_TIMEOUT_CAP_SECONDS = 25.0


def primary_timeout_seconds(content_length: int) -> float:
    audio_seconds = max(content_length - 44, 0) / WAV_BYTES_PER_SECOND
    scaled = audio_seconds * PRIMARY_SECONDS_PER_AUDIO_SECOND + PRIMARY_TIMEOUT_HEADROOM_SECONDS
    return max(
        settings.stt_primary_timeout_floor_seconds, min(scaled, PRIMARY_TIMEOUT_CAP_SECONDS)
    )


primary_cooloff = Cooloff("stt primary", "stt_primary_cooloff_seconds")


def _reply_text(resp: httpx.Response) -> str | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    text = body.get("text") if isinstance(body, dict) else None
    return text if isinstance(text, str) else None


@router.post("/transcribe", response_model=TranscribeResponse)
async def transcribe_audio(request: Request):
    content = await request.body()
    if not content:
        raise HTTPException(status_code=400, detail="Empty audio content")

    content_type = request.headers.get("content-type", "audio/wav")
    client = get_client()
    files = {"file": ("audio.wav", content, content_type)}

    if settings.stt_primary_url and not primary_cooloff.skip():
        # The primary's timeout follows the clip length, capped below the client's 30 s so
        # Whisper still has time to answer; any failure or unusable reply falls to Whisper.
        # Only a timeout starts the cool-off: a fast failure costs nothing to retry.
        primary = settings.stt_primary_model or settings.stt_primary_url
        start = time.monotonic()
        try:
            resp = await client.post(
                f"{settings.stt_primary_url}/audio/transcriptions",
                files=files,
                data={"model": settings.stt_primary_model, "prompt": settings.whisper_stt_prompt},
                timeout=primary_timeout_seconds(len(content)),
            )
            text = _reply_text(resp) if resp.status_code == 200 else None
            if text is not None:
                logger.info(
                    "stt answered by %s in %d ms", primary, (time.monotonic() - start) * 1000
                )
                return TranscribeResponse(text=text.strip())
            logger.warning(
                "stt primary %s gave no transcript (status %d), falling back to whisper",
                primary,
                resp.status_code,
            )
        except httpx.TimeoutException:
            primary_cooloff.start()
        except httpx.RequestError as exc:
            logger.warning(
                "stt primary %s failed (%s), falling back to whisper",
                primary,
                type(exc).__name__,
            )

    url = f"{settings.whisper_stt_url}/audio/transcriptions"
    data = {"model": settings.whisper_stt_model, "prompt": settings.whisper_stt_prompt}
    start = time.monotonic()
    try:
        resp = await client.post(url, files=files, data=data)
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Whisper transcription timed out")
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Whisper service unreachable: {exc}")

    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    logger.info(
        "stt answered by %s in %d ms", settings.whisper_stt_model, (time.monotonic() - start) * 1000
    )
    result = resp.json()
    return TranscribeResponse(text=result.get("text", "").strip())


@router.get("/voices")
async def list_voices():
    return {
        "engines": ["kokoro", "fish"],
        "default_engine": settings.default_tts_engine,
        "default_voice": settings.default_tts_voice,
        "kokoro_voices": [
            {"id": "am_adam", "name": "Adam (Calm American)", "gender": "male"},
            {"id": "am_michael", "name": "Michael (American)", "gender": "male"},
            {"id": "af_bella", "name": "Bella (Warm American)", "gender": "female"},
            {"id": "af_sarah", "name": "Sarah (American)", "gender": "female"},
            {"id": "af_nicole", "name": "Nicole (Whispering/Soft)", "gender": "female"},
            {"id": "bm_george", "name": "George (British Butler)", "gender": "male"},
            {"id": "bf_emma", "name": "Emma (British)", "gender": "female"},
        ],
    }
