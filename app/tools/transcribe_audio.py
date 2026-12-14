from collections.abc import Callable
import json

from app import prompts
from app.tools.contract import Deferred, MalformedToolArguments, PreparedCall, ToolError


class TranscribeAudio:
    definition = {
        "type": "function",
        "function": {
            "name": "transcribe_audio",
            "description": prompts.DEFAULT_TRANSCRIBE_AUDIO_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {"attachment_id": {"type": "string"}},
                "required": ["attachment_id"],
                "additionalProperties": False,
            },
        },
    }
    def __init__(self, attachment_id: str | None, accept: Callable[[], Deferred]):
        self.attachment_id = attachment_id
        self.accept = accept
        self.available = attachment_id is not None

    def instructions(self, offered: bool) -> str:
        if self.attachment_id is not None and not self.available:
            return prompts.DEFAULT_TRANSCRIPTION_QUEUED_INSTRUCTIONS
        return prompts.DEFAULT_TRANSCRIBE_AUDIO_INSTRUCTIONS if offered else ""

    def prepare(self, arguments: str) -> PreparedCall:
        if self.attachment_id is None:
            raise ToolError("Attach an audio file to this message to transcribe it.")
        if not self.available:
            raise ToolError("The transcription job for this message is already queued.")
        try:
            args = json.loads(arguments)
        except ValueError as exc:
            raise MalformedToolArguments("The model returned an invalid transcription request.") from exc
        if args != {"attachment_id": self.attachment_id}:
            raise ToolError("Use the audio attachment ID supplied with this message.")

        async def run(_deadline: float) -> Deferred:
            return self.accept()

        return PreparedCall(run)

    def finish(self, result: Deferred) -> Deferred:
        self.available = False
        return result
