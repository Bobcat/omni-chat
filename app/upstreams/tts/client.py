"""Stream synthesized speech from TTS Pool over gRPC."""

from collections.abc import AsyncGenerator
import json
from pathlib import Path

import grpc

from .proto import tts_pb2


class TTSPool:
    def __init__(self, channel: grpc.aio.Channel, settings: dict):
        self.settings = settings
        self.voice = tts_pb2.VoiceSpec(preset=settings["preset"])
        if reference_dir := settings.get("reference_dir"):
            directory = Path(reference_dir).expanduser()
            metadata = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
            reference_text = metadata.get("reference_text")
            if not isinstance(reference_text, str) or not reference_text.strip():
                raise ValueError("The TTS voice reference requires reference_text in meta.json.")
            self.voice.reference_audio.CopyFrom(tts_pb2.ReferenceAudio(
                mime_type="audio/wav",
                data=(directory / "audio.wav").read_bytes(),
                prompt_text=reference_text.strip(),
                also_use_as_reference=True,
            ))
        self.synthesize = channel.unary_stream(
            "/tts.v1.TTSService/Synthesize",
            request_serializer=tts_pb2.SynthesisRequest.SerializeToString,
            response_deserializer=tts_pb2.SynthesisEvent.FromString,
        )

    async def speak(self, text: str, consumer: str) -> AsyncGenerator:
        request = tts_pb2.SynthesisRequest(
            model=self.settings["model"],
            input=text,
            language=self.settings["language"],
            fairness_key=consumer,
            voice=self.voice,
            output_encoding=tts_pb2.AUDIO_ENCODING_PCM_S16LE,
        )
        call = self.synthesize(request, timeout=float(self.settings["timeout_s"]))
        try:
            async for event in call:
                yield event
        finally:
            call.cancel()
