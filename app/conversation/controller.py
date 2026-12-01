import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
import json
from dataclasses import asdict, dataclass, field
from time import monotonic
from typing import Any

from app.tools.web_search import (
    TEXT_SEARCH_CITATIONS,
    VOICE_SEARCH_CITATIONS,
    WEB_SEARCH_INSTRUCTIONS,
    WEB_SEARCH_TOOL,
    WebSearch,
    WebSearchError,
)
from app.upstreams.llm_pool import INTERRUPTED_MARKER, LLMPool, PoolError


@dataclass
class SpokenReply:
    response_id: str
    user: dict[str, str]
    segments: list[str] = field(default_factory=list)
    played_through: int = 0
    audio_finished: bool = False
    audio_failed: bool = False
    text_chunks: list[str] = field(default_factory=list)


@dataclass
class Conversation:
    messages: list[dict[str, str]] = field(default_factory=list)
    web_search: WebSearch | None = field(default=None, kw_only=True)
    playback: SpokenReply | None = field(default=None, init=False)
    last_activity: float = field(default_factory=monotonic, init=False)
    voice_connections: int = field(default=0, init=False)
    _interrupted: set[int] = field(default_factory=set, init=False)
    _replying: bool = field(default=False, init=False)

    def idle_before(self, cutoff: float) -> bool:
        return (
            self.last_activity < cutoff
            and self.voice_connections == 0
            and not self._replying
            and self.playback is None
        )

    def mark_played(self, response_id: str, segment: int) -> None:
        playback = self.playback
        if playback is None or playback.response_id != response_id:
            return
        if type(segment) is not int or not 0 <= segment <= len(playback.segments):
            raise ValueError("Invalid playback position.")
        playback.played_through = max(playback.played_through, segment)

    def finish_playback(
        self, response_id: str | None, *, interrupted: bool, text_only: bool = False,
    ) -> str | None:
        playback = self.playback
        if playback is None or playback.response_id != response_id:
            return None
        if text_only or playback.audio_failed:
            text = "".join(playback.text_chunks)
        else:
            text = " ".join(playback.segments[:playback.played_through])
        self.messages.extend((playback.user, {"role": "assistant", "content": text}))
        if interrupted:
            self._interrupted.add(len(self.messages) - 1)
        self.playback = None
        return text

    async def reply(
        self,
        pool: LLMPool,
        text: str,
        *,
        spoken: bool = False,
        response_id: str | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        if self._replying or self.playback is not None:
            yield {"type": "error", "message": "A reply is already in progress."}
            return

        self._replying = True
        user = {"role": "user", "content": text}
        messages: list[dict[str, Any]] = [
            {**message, "content": f"{message['content']}\n\n{INTERRUPTED_MARKER}".strip()}
            if index in self._interrupted else message
            for index, message in enumerate(self.messages)
        ]
        messages.append(user)
        chunks = []
        if response_id is not None:
            self.playback = SpokenReply(response_id, user, text_chunks=chunks)
        search = self.web_search
        tool_instructions = ""
        if search is not None:
            citations = VOICE_SEARCH_CITATIONS if spoken else TEXT_SEARCH_CITATIONS
            tool_instructions = WEB_SEARCH_INSTRUCTIONS + citations
            if search.market:
                tool_instructions += (
                    f" The default shopping market is {search.market}."
                    " A country requested by the user takes precedence."
                )
        try:
            rounds = ([WEB_SEARCH_TOOL], []) if search is not None else ([],)
            for tools in rounds:
                calls = []
                upstream = pool.stream_reply(
                    messages,
                    spoken=spoken,
                    interrupted=bool(self._interrupted),
                    tools=tools,
                    tool_instructions=tool_instructions,
                )
                async with aclosing(upstream) as events:
                    async for chunk in events:
                        if isinstance(chunk, str):
                            chunks.append(chunk)
                            yield {"type": "delta", "text": chunk}
                        else:
                            calls = chunk

                if not calls:
                    break
                if search is None or not tools:
                    raise PoolError("llm-pool requested an unavailable tool.")
                call_id, arguments = self._web_search_call(calls)
                activity = {"type": "tool_call", "id": call_id, "name": WEB_SEARCH_TOOL["function"]["name"]}

                try:
                    request = search.prepare(arguments)
                except WebSearchError as exc:
                    yield {**activity, "status": "failed", "error": str(exc)}
                    raise PoolError(str(exc)) from exc

                yield {
                    **activity, "status": "started",
                    "arguments": request.arguments, "query": request.query,
                }
                try:
                    sources = await search.search(request)
                    result = {"results": [
                        {"number": index, **asdict(source)}
                        for index, source in enumerate(sources, 1)
                    ]}
                    yield {
                        **activity, "status": "completed", "sources": [
                            {"title": source.title, "url": source.url} for source in sources
                        ],
                    }
                except WebSearchError as exc:
                    result = {"error": str(exc)}
                    yield {**activity, "status": "failed", "error": result["error"]}

                messages.extend((
                    {"role": "assistant", "content": "".join(chunks), "tool_calls": calls},
                    {"role": "tool", "tool_call_id": call_id, "content": json.dumps(result, ensure_ascii=False)},
                ))
                if chunks:
                    chunks.append("\n\n")
                    yield {"type": "delta", "text": "\n\n"}

            reply = "".join(chunks)
            if not reply.strip():
                raise PoolError("The model returned an empty reply.")
            if response_id is None:
                self.messages.extend((user, {"role": "assistant", "content": reply}))
            terminal = {"type": "done"}
        except (asyncio.CancelledError, GeneratorExit):
            partial = "".join(chunks)
            if response_id is None and spoken and partial.strip():
                self.messages.extend((user, {"role": "assistant", "content": partial}))
            raise
        except PoolError as exc:
            if response_id is not None:
                self.playback = None
            terminal = {"type": "error", "message": str(exc)}
        finally:
            self._replying = False
            self.last_activity = monotonic()

        yield terminal

    @staticmethod
    def _web_search_call(calls: list[dict[str, Any]]) -> tuple[str, str]:
        try:
            call, = calls
            function = call["function"]
            call_id, arguments = call["id"], function["arguments"]
            if (
                call["type"] == "function"
                and function["name"] == WEB_SEARCH_TOOL["function"]["name"]
                and isinstance(call_id, str)
                and bool(call_id)
                and isinstance(arguments, str)
            ):
                return call_id, arguments
        except (KeyError, TypeError, ValueError):
            pass
        raise PoolError("llm-pool requested an invalid web search.")
