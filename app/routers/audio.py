import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.config import settings
from app.http_client import get_client

logger = logging.getLogger(__name__)

router = APIRouter()


class SpeechRequest(BaseModel):
    text: str
    voice: str | None = None
    engine: Literal["kokoro", "fish"] | None = None
    format: str = "mp3"


class TranscribeResponse(BaseModel):
    text: str


async def _stream_tts_response(
    url: str,
    payload: dict,
    headers: dict | None,
    media_type: str,
    service_name: str,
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

    async def _body_stream() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.aiter_bytes(chunk_size=4096):
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(_body_stream(), media_type=media_type)


@router.post("/speech")
async def synthesize_speech(body: SpeechRequest):
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty")

    engine = body.engine or settings.default_tts_engine
    voice = body.voice or settings.default_tts_voice
    media_type = "audio/mpeg" if body.format == "mp3" else "audio/wav"

    if engine == "kokoro":
        url = f"{settings.kokoro_tts_url}/audio/speech"
        payload = {
            "model": "kokoro",
            "voice": voice,
            "input": body.text,
            "response_format": body.format,
        }
        return await _stream_tts_response(url, payload, None, media_type, "Kokoro TTS")

    if engine == "fish":
        if not settings.fish_audio_api_key:
            raise HTTPException(status_code=503, detail="Fish Audio API key not configured")
        url = "https://api.fish.audio/v1/tts"
        headers = {
            "Authorization": f"Bearer {settings.fish_audio_api_key}",
            "Content-Type": "application/json",
            "model": "drama-3",
        }
        payload = {
            "text": body.text,
            "reference_id": body.voice if body.voice else None,
            "format": body.format,
            "streaming": True,
        }
        return await _stream_tts_response(url, payload, headers, media_type, "Fish Audio")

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


class PrimaryCooloff:
    """Skips a primary that timed out until stt_primary_cooloff_seconds have passed."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._until: float | None = None

    def skip(self) -> bool:
        if self._until is None:
            return False
        if self._clock() < self._until:
            return True
        self._until = None
        logger.info("stt primary cool-off over, trying the primary again")
        return False

    def start(self) -> None:
        self._until = self._clock() + settings.stt_primary_cooloff_seconds
        logger.warning(
            "stt primary timed out, sending speech to whisper for %d s",
            settings.stt_primary_cooloff_seconds,
        )


primary_cooloff = PrimaryCooloff()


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
