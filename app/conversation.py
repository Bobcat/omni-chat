from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, field

from app.upstreams.llm_pool import LLMPool, PoolError


@dataclass
class Conversation:
    messages: list[dict[str, str]] = field(default_factory=list)
    _replying: bool = field(default=False, init=False)

    async def reply(self, pool: LLMPool, text: str) -> AsyncGenerator[dict[str, str], None]:
        if self._replying:
            yield {"type": "error", "message": "A reply is already in progress."}
            return

        self._replying = True
        messages = [*self.messages, {"role": "user", "content": text}]
        chunks = []
        try:
            async with aclosing(pool.stream_reply(messages)) as upstream:
                async for chunk in upstream:
                    chunks.append(chunk)
                    yield {"type": "delta", "text": chunk}

            reply = "".join(chunks)
            if not reply.strip():
                raise PoolError("The model returned an empty reply.")
            self.messages = [*messages, {"role": "assistant", "content": reply}]
            terminal = {"type": "done"}
        except PoolError as exc:
            terminal = {"type": "error", "message": str(exc)}
        finally:
            self._replying = False

        yield terminal
