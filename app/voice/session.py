"""Coordinate speech recognition, model replies and audio playback."""

import asyncio
from collections.abc import Callable
from contextlib import aclosing
import json
import logging
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import WebSocket
import grpc
from realtime_asr_engine import ASRResult, ASRWorkItem, AudioFormat, LiveASRRunner
from realtime_asr_engine.runner import DispatchDecision
from realtime_asr_engine.vad_silero import SileroVadGate

from app.agent.tool_loop import Conversation, default_chat_settings
from app.agent.tools.contract import ReplyTool
from app.config import LIMITS, PCM_BYTES_PER_MS, SAMPLE_RATE_HZ, ChatSettings, VoiceSettings
from app.upstreams.asr.pool import ASRPool, ASRPoolError
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.tts.client import TTSPool
from app.voice.turn_taking import RealtimeTurnEngine


_vad_lock = Lock()
logger = logging.getLogger(__name__)
VOICE_LANGUAGE_PATTERN = r"^(?:auto|[a-z]{2,3})$"
# Skip labels and download destinations, including ones still arriving in the stream.
SENTENCE_BREAK = re.compile(r"\[[^\[\]\n]*|<attachment:/output/[^>\n]*|(?P<end>[.!?](?=\s)|\n\n)")
SPEECH_DOWNLOAD = re.compile(r"\[([^\[\]\n]+)\]\((?:<attachment:/output/[^>\n]+>|attachment:/output/(?:[^\s()]|\([^()\n]*\))+)\)")
SPEECH_EMPHASIS = re.compile(
    r"(?m)^[ \t]*\*{3,}[ \t]*$|(?<![\w*\\])(\*{1,3})(?![\s*])([^*\n]+?)(?<!\s)\1(?![\w*])"
)


def detect_speech(detector: SileroVadGate, pcm: bytes) -> bool:
    # The turn detector and ASR dispatch share the Silero model across sessions.
    with _vad_lock:
        observation = detector.should_enqueue_pcm16(pcm, allow_hangover=False)
    return observation["allow"] and observation["reason"] == "speech"


def dispatch_asr(runner: LiveASRRunner, detector: SileroVadGate, *, force: bool) -> DispatchDecision:
    with _vad_lock:
        return runner.maybe_dispatch_work(now_mono=monotonic(), force=force, detector=detector)


class VoiceSession:
    def __init__(
        self,
        socket: WebSocket,
        conversation: Conversation,
        asr: ASRPool,
        llm: LLMPool,
        settings: VoiceSettings,
        tts: TTSPool | None,
        *,
        language: str | None = None,
        controls: dict[str, str | bool | int] | None = None,
        settings_for_reply: Callable[[], ChatSettings] = default_chat_settings,
        file_restriction: str | None = None,
        tools_for_reply: Callable[[], list[ReplyTool]] = list,
        public: bool = False,
    ):
        self.socket = socket
        self.conversation = conversation
        self.asr = asr
        self.llm = llm
        self.settings = settings
        self.language = language
        self.controls = controls
        self.settings_for_reply = settings_for_reply
        self.file_restriction = file_restriction
        self.tools_for_reply = tools_for_reply
        self.public = public
        self.tts = tts
        self.send_lock = asyncio.Lock()
        self.consumer = f"omnichat_{uuid4().hex}"
        self.turns = RealtimeTurnEngine(settings.turn_silence_ms, settings.interrupt_ms)
        self.recent = bytearray()
        self.audio_ms = 0
        self.runner: LiveASRRunner | None = None
        self.ending = False
        self.preview = ""
        self.work: asyncio.Task[ASRResult] | None = None
        self.final_work = False
        self.reply: asyncio.Task[bool] | None = None
        self.response_id: str | None = None
        self.stopping_response_id: str | None = None
        self.stop_result: dict = {}
        self.overlap = bytearray()
        self.audio_started = False
        self.paused = False

    async def run(self) -> None:
        detector = await asyncio.to_thread(
            SileroVadGate, settings=self.settings.runner.vad, sample_rate_hz=SAMPLE_RATE_HZ
        )
        await self._send({"type": "voice_ready"})
        receive = asyncio.create_task(self.socket.receive())
        try:
            while True:
                tasks = {task for task in (receive, self.work, self.reply) if task is not None}
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

                if receive.done():
                    packet = receive.result()
                    if packet["type"] == "websocket.disconnect":
                        return
                    receive = asyncio.create_task(self.socket.receive())
                    if packet.get("text") is not None:
                        await self._control(json.loads(packet["text"]))
                    else:
                        frame = packet.get("bytes")
                        if not frame or len(frame) % 2 or len(frame) > LIMITS.voice_frame_bytes:
                            raise ValueError("Voice expects mono PCM16 audio frames.")
                        await self._audio(frame, detector)

                if self.work is not None and self.work.done():
                    result = self.work.result()
                    self.work = None
                    if self.runner is not None:
                        self.runner.apply_result(result)
                        if self.final_work:
                            self.runner.commit_preview_tail(
                                include_recording_end=False, max_t1_ms=result.t1_ms
                            )
                            self.runner.advance_offsets_to(t1_ms=result.t1_ms)
                        text = self._transcript()
                        if text != self.preview:
                            self.preview = text
                            await self._send({"type": "transcript", "text": text})

                if self.reply is not None and self.reply.done():
                    has_audio = self.reply.result()
                    self.reply = None
                    if not has_audio and self.response_id is not None:
                        if self.tts is not None:
                            await self._commit_playback(
                                self.response_id, interrupted=False, text_only=True
                            )
                        self._clear_response()

                await self._advance(detector)
        finally:
            tasks = [task for task in (receive, self.work, self.reply) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.conversation.finish_playback(self.stopping_response_id or self.response_id, interrupted=True)

    async def _audio(self, frame: bytes, detector: SileroVadGate) -> None:
        self.audio_ms += len(frame) // PCM_BYTES_PER_MS
        self.recent.extend(frame)
        del self.recent[:-self.settings.vad_window_bytes]
        if self.ending:
            return

        speaking = await asyncio.to_thread(detect_speech, detector, bytes(self.recent))

        if self.response_id is not None:
            await self._overlap(frame, speaking)
            return

        if self.runner is None and speaking:
            self._begin_turn(self.recent)
        elif self.runner is not None:
            self.runner.ingest_audio(frame)

        if self.turns.observe(audio_ms=self.audio_ms, speech=speaking):
            if self.runner is not None:
                self.ending = True
                self.recent.clear()
                self.runner.finalize_input()


    def _begin_turn(self, pcm: bytes) -> None:
        self.runner = LiveASRRunner(
            audio_format=AudioFormat(SAMPLE_RATE_HZ, 1, 2),
            settings=self.settings.runner,
            language=self.language,
        )
        self.runner.ingest_audio(pcm)

    async def _overlap(self, frame: bytes, speaking: bool) -> None:
        if self.turns.overlap_started_ms is not None:
            self.overlap.extend(frame)
        elif speaking:
            self.overlap[:] = self.recent
        action = self.turns.observe_overlap(
            audio_ms=self.audio_ms, speech=speaking, playing=(self.tts is not None)
        )
        if action == "pause":
            self.paused = True
            await self._send({"type": "playback_pause", "response_id": self.response_id})
        elif action == "resume":
            self.paused = False
            await self._send({"type": "playback_resume", "response_id": self.response_id})
        elif action == "yield":
            speech = bytes(self.overlap)
            await self._interrupt()
            self._begin_turn(speech)
            self.turns.observe(audio_ms=self.audio_ms, speech=True)
        if not speaking:
            self.overlap.clear()

    async def _control(self, event: dict) -> None:
        if not isinstance(event, dict):
            raise ValueError("Voice control messages must be objects.")
        kind = event.get("type")
        if kind == "set_language":
            language = event.get("language")
            if not isinstance(language, str) or not re.fullmatch(VOICE_LANGUAGE_PATTERN, language):
                raise ValueError("Invalid voice language.")
            # Each turn keeps the language it received when its ASR runner started.
            self.language = None if language == "auto" else language
            return
        if kind not in {"playback_progress", "playback_stopped", "playback_ended", "cancel_reply"}:
            raise ValueError("Unknown voice control message.")
        response_id = event.get("response_id")
        if not response_id or response_id not in (self.response_id, self.stopping_response_id):
            return
        if kind == "cancel_reply" and response_id == self.response_id:
            await self._interrupt()
        interrupted = kind in {"playback_stopped", "cancel_reply"}
        if interrupted and response_id != self.stopping_response_id:
            return
        self.conversation.mark_played(response_id, event.get("played_through"))
        if kind == "playback_progress":
            return
        playback = self.conversation.playback
        if kind == "playback_ended" and (
            playback is None
            or not playback.audio_finished
            or playback.played_through != len(playback.segments)
        ):
            raise ValueError("Playback ended before the final segment.")
        await self._commit_playback(response_id, interrupted=interrupted)
        if response_id == self.stopping_response_id:
            self.stopping_response_id = None
        else:
            self._clear_response()

    async def _commit_playback(
        self, response_id: str, *, interrupted: bool, text_only: bool = False,
    ) -> None:
        playback = self.conversation.playback
        if playback is None or playback.response_id != response_id:
            return
        try:
            turn = self.conversation.finish_playback(
                response_id, interrupted=interrupted, text_only=text_only
            )
        except PoolError as exc:
            await self._send({
                "type": "error", "message": str(exc), "unsaved": True, "response_id": response_id,
                "text": playback.turn.assistant, "files": playback.turn.files or "unchanged",
            })
            return
        if turn is not None:
            await self._send({
                "type": "playback_committed", "response_id": response_id, "turn": turn.for_browser(),
            })

    async def _interrupt(self) -> None:
        response_id = self.response_id
        event = {"type": "interrupted", "response_id": response_id}
        if self.tts is not None:
            self.stopping_response_id = response_id
        self._clear_response()
        if self.reply is not None:
            self.reply.cancel()
        if self.tts is not None:
            await self._send(event)
        if self.reply is not None:
            await asyncio.gather(self.reply, return_exceptions=True)
            self.reply = None
        if self.tts is None:
            await self._send({**event, **self.stop_result})
            self.stop_result.clear()

    def _clear_response(self) -> None:
        self.response_id = None
        self.paused = False
        self.audio_started = False
        self.turns.overlap_started_ms = None
        self.overlap.clear()

    async def _send(self, event: dict | bytes) -> None:
        async with self.send_lock:
            if isinstance(event, bytes):
                await self.socket.send_bytes(event)
            else:
                await self.socket.send_json(event)

    def _transcript(self) -> str:
        state = self.runner.transcript_state
        parts = [segment.text.strip() for segment in state.committed_segments]
        parts.append(state.preview.text.strip())
        return " ".join(part for part in parts if part)

    async def _advance(self, detector: SileroVadGate) -> None:
        if self.runner is None or self.work is not None:
            return
        # A forced final decode bypasses the speech gate. Skip it if the
        # gate never opened and no audio went to ASR.
        unconfirmed = (
            self.runner.speech_gate_state == "quiet" and self.runner.last_submitted_t1_ms == 0
        )
        if self.ending and (unconfirmed or self.runner.is_drained()):
            if self.stopping_response_id is not None:
                return
            text = self._transcript()
            self.runner = None
            self.ending = False
            self.preview = ""
            await self._send({"type": "transcript", "text": ""})
            if text:
                self.response_id = uuid4().hex
                self.reply = asyncio.create_task(self._reply(text, self.response_id))
            return

        decision = await asyncio.to_thread(dispatch_asr, self.runner, detector, force=self.ending)
        if decision.error:
            raise RuntimeError(f"ASR speech gate failed: {decision.error}")
        work = decision.work_decision.work_item
        if work is not None:
            self.final_work = self.ending
            self.work = asyncio.create_task(self._transcribe(work, final=self.final_work))

    async def _transcribe(self, work: ASRWorkItem, *, final: bool) -> ASRResult:
        try:
            return await self.asr.transcribe(work, self.consumer, self.settings.asr)
        except ASRPoolError:
            if final:
                raise
            logger.warning("ASR preview failed")
            # Keep untranscribed audio available for the next decode.
            return ASRResult(work.sequence_id, work.t0_ms, work.t0_ms, ok=False)

    async def _reply(self, text: str, response_id: str) -> bool:
        settings = self.settings_for_reply()
        handlers = self.tools_for_reply()
        await self._send({
            "type": "spoken_turn",
            "text": text,
            "response_id": response_id,
            "audio": self.tts is not None,
        })
        queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
        speech = None if self.tts is None else asyncio.create_task(self._speak(queue, response_id))
        remainder = ""
        number = 1
        try:
            replies = self.conversation.reply(
                self.llm, text, spoken=True, response_id=response_id if speech is not None else None,
                controls=self.controls, settings=settings, handlers=handlers, public=self.public,
                file_restriction=self.file_restriction,
                on_saved_stop=lambda turn: self.stop_result.update(turn=turn.for_browser()),
                on_unsaved_stop=lambda files: self.stop_result.update(type="error", unsaved=True, files=files),
            )
            async with aclosing(replies) as events:
                async for event in events:
                    if event["type"] == "error" and speech is not None:
                        speech.cancel()
                    await self._send(event)
                    if event["type"] == "error":
                        if speech is not None:
                            await self._send({"type": "audio_cancel", "response_id": response_id})
                        return False
                    if speech is None:
                        continue
                    if event["type"] == "model_round":
                        if remainder.strip():
                            queue.put_nowait((number, remainder.strip()))
                        remainder = ""
                        number = event["round"]
                    elif event["type"] == "delta":
                        remainder += event["text"]
                        while match := next((m for m in SENTENCE_BREAK.finditer(remainder) if m["end"]), None):
                            piece = remainder[:match.end()].strip()
                            remainder = remainder[match.end():]
                            if piece:
                                queue.put_nowait((number, piece))
            if speech is None:
                return False
            if remainder.strip():
                queue.put_nowait((number, remainder.strip()))
            queue.put_nowait(None)
            return await speech
        finally:
            if speech is not None:
                if not speech.done():
                    speech.cancel()
                await asyncio.gather(speech, return_exceptions=True)

    async def _speak(self, queue: asyncio.Queue[tuple[int, str] | None], response_id: str) -> bool:
        segment = 1
        try:
            while (piece := await queue.get()) is not None:
                number, text = piece
                text = SPEECH_EMPHASIS.sub(lambda match: match.group(2) or "", text).strip()
                spoken = SPEECH_DOWNLOAD.sub(r"\1", text)
                if not spoken:
                    continue
                has_pcm = False
                async with aclosing(self.tts.speak(spoken, self.consumer)) as events:
                    async for event in events:
                        if event.HasField("started"):
                            await self._send({
                                "type": "audio_format",
                                "response_id": response_id,
                                "segment": segment,
                                "rate": event.started.sample_rate_hz,
                                "channels": event.started.channel_count,
                                "paused": self.paused,
                            })
                        elif event.HasField("audio_chunk") and event.audio_chunk.pcm:
                            has_pcm = self.audio_started = True
                            await self._send(event.audio_chunk.pcm)
                if has_pcm:
                    self.conversation.playback.segments.append((number, text))
                    await self._send({
                        "type": "audio_segment_end",
                        "response_id": response_id,
                        "segment": segment,
                    })
                    segment += 1
            if self.audio_started:
                self.conversation.playback.audio_finished = True
                await self._send({"type": "audio_end", "response_id": response_id})
            return self.audio_started
        except grpc.aio.AioRpcError:
            logger.exception("TTS pool stream failed")
            self.conversation.playback.audio_failed = True
            await self._send({"type": "audio_error", "response_id": response_id})
            return False
