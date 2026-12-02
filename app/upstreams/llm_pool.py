from collections.abc import AsyncGenerator
from datetime import datetime
import json
from typing import Any

import httpx


ASSISTANT_INSTRUCTIONS = (
    "You are OmniChat, a helpful general-purpose assistant. "
    "Use the user's language unless asked otherwise."
)
VOICE_INSTRUCTIONS = (
    " Your reply will be spoken aloud. Follow the language of the conversation unless "
    "the user asks for another language. Start with the answer and use natural spoken "
    "sentences in plain text. Avoid Markdown, decorative punctuation, emojis, and stage "
    "directions. Use words for symbols that need to be spoken. Be brief by default "
    "and give the full answer when the user asks for a story or more detail."
)


INTERRUPTED_MARKER = "[Playback interrupted]"
INTERRUPTION_INSTRUCTIONS = (
    f" {INTERRUPTED_MARKER} marks a reply that ended early during voice mode. "
    "Answer a new question or follow a new request, even if the user also told you to stop "
    "the earlier reply. If they only ask you to stop or wait, acknowledge briefly and wait. "
    "If they ask to continue, or briefly acknowledge immediately after interrupting, "
    "continue from the relevant interruption marker. The preceding assistant text contains "
    "the fully played segments or the text displayed after synthesis failed. Do not repeat "
    "or recap it, even after an intervening acknowledgement. Do not include the interruption "
    "marker in your reply."
)


class PoolError(RuntimeError):
    pass


class LLMPool:
    def __init__(self, client: httpx.AsyncClient, model: str):
        self.client = client
        self.model = model

    async def stream_reply(
        self,
        messages: list[dict[str, Any]],
        *,
        spoken: bool = False,
        interrupted: bool = False,
        tools: list[dict[str, Any]] | None = None,
        tool_instructions: str = "",
    ) -> AsyncGenerator[str | list[dict[str, Any]], None]:
        payload = {
            "model": self.model,
            "messages": messages,
            "instructions": (
                ASSISTANT_INSTRUCTIONS
                + (VOICE_INSTRUCTIONS if spoken else "")
                + (INTERRUPTION_INSTRUCTIONS if interrupted else "")
                + tool_instructions
                + " Use the server clock for date and time questions, adjusting to the requested timezone."
                + " Current server date and time at the start of this request: "
                f"{datetime.now().astimezone().isoformat(timespec='seconds')}."
            ),
            "decoding": {"max_tokens": 1024},
            "stream": True,
            "fairness_key": "omni-chat",
        }
        if tools:
            payload["tools"] = tools
            payload["parallel_tool_calls"] = True
        try:
            async with self.client.stream("POST", "/v1/responses", json=payload) as response:
                response.raise_for_status()
                event = ""
                # llm-pool emits one JSON data line per SSE event.
                async for line in response.aiter_lines():
                    if line.startswith("event:"):
                        event = line.removeprefix("event:").strip()
                    elif line.startswith("data:"):
                        if event == "response.output_text.delta":
                            delta = json.loads(line.removeprefix("data:"))["delta"]
                            if not isinstance(delta, str):
                                raise PoolError("llm-pool sent an invalid text fragment.")
                            yield delta
                        elif event == "response.completed":
                            completed = json.loads(line.removeprefix("data:"))
                            if not isinstance(completed, dict):
                                raise PoolError("llm-pool sent an invalid completion.")
                            calls = completed.get("tool_calls", [])
                            if not isinstance(calls, list):
                                raise PoolError("llm-pool sent invalid tool calls.")
                            if calls:
                                yield calls
                            return
                        elif event == "response.failed":
                            raise PoolError("llm-pool failed to generate the reply.")
        except httpx.HTTPStatusError as exc:
            raise PoolError(
                f"llm-pool rejected the request (HTTP {exc.response.status_code})."
            ) from exc
        except httpx.RequestError as exc:
            raise PoolError("The connection to llm-pool could not complete.") from exc
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise PoolError("llm-pool sent an invalid reply.") from exc

        raise PoolError("llm-pool ended the reply early.")
