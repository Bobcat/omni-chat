"""Send audio to ASR Pool and decode recognition results."""

import asyncio
from contextlib import suppress
from io import BytesIO
import json
from uuid import uuid4
import wave

import httpx
from realtime_asr_engine import ASRResult, ASRWorkItem, TranscriptSegment

from app.config import SAMPLE_RATE_HZ


class ASRPoolError(RuntimeError):
    pass


class ASRPool:
    def __init__(self, client: httpx.AsyncClient, timeout_s: float):
        self.client = client
        self.timeout_s = timeout_s

    async def transcribe(self, work: ASRWorkItem, consumer: str, options: dict) -> ASRResult:
        request_id = f"omnichat_{uuid4().hex}"
        path = f"/asr/v1/requests/{request_id}"
        payload = {
            "schema_version": "asr_v2",
            "request_id": request_id,
            "consumer_id": consumer,
            "priority": "interactive",
            "routing": {"fairness_key": consumer},
            "audio": {
                "format": "wav",
                "duration_ms": max(1, work.t1_ms - work.t0_ms),
                "sample_rate_hz": SAMPLE_RATE_HZ,
                "channels": 1,
            },
            "options": {**options, "language": work.language},
            "outputs": {"text": True, "segments": True, "srt": False, "srt_inline": False},
        }
        audio = BytesIO()
        with wave.open(audio, "wb") as wav:
            wav.setparams((1, 2, SAMPLE_RATE_HZ, 0, "NONE", "not compressed"))
            wav.writeframes(work.pcm16le)

        terminal = False
        try:
            async with asyncio.timeout(self.timeout_s):
                response = await self.client.post(
                    "/asr/v1/requests",
                    data={"request_json": json.dumps(payload)},
                    files={"audio_file": ("turn.wav", audio.getvalue(), "audio/wav")},
                )
                response.raise_for_status()
                while True:
                    response = await self.client.get(path)
                    response.raise_for_status()
                    status = response.json()
                    state = status["state"]
                    if state == "completed":
                        terminal = True
                        result = status["response"]["result"]
                        return _result(work, result)
                    if state in {"failed", "cancelled"}:
                        terminal = True
                        raise ASRPoolError("ASR could not transcribe the turn.")
                    await asyncio.sleep(0.075)
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            raise ASRPoolError("Could not get a transcript from asr-pool.") from exc
        finally:
            if not terminal:
                with suppress(httpx.HTTPError):
                    await self.client.post(f"{path}/cancel", timeout=2.0)


def _result(work: ASRWorkItem, result: dict) -> ASRResult:
    segments = []
    for index, segment in enumerate(result.get("segments") or []):
        text = str(segment.get("text") or "").strip()
        if not text:
            continue
        if "start" not in segment or "end" not in segment:
            continue
        start = min(work.t1_ms, work.t0_ms + max(0, round(float(segment["start"]) * 1000)))
        end = min(work.t1_ms, work.t0_ms + max(0, round(float(segment["end"]) * 1000)))
        segments.append(TranscriptSegment(str(index), text, start, max(start, end)))
    return ASRResult(
        work.sequence_id,
        work.t0_ms,
        work.t1_ms,
        text=str(result.get("text") or ""),
        segments=tuple(segments),
    )
