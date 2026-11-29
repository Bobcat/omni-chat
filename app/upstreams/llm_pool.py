from collections.abc import AsyncGenerator
import json

import httpx


class PoolError(RuntimeError):
    pass


class LLMPool:
    def __init__(self, client: httpx.AsyncClient, model: str):
        self.client = client
        self.model = model

    async def stream_reply(
        self, messages: list[dict[str, str]]
    ) -> AsyncGenerator[str, None]:
        payload = {
            "model": self.model,
            "messages": messages,
            "instructions": (
                "You are OmniChat, a helpful general-purpose assistant. "
                "Use the user's language unless asked otherwise."
            ),
            "stream": True,
            "fairness_key": "omni-chat",
        }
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
