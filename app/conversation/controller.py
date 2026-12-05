import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from time import monotonic
from typing import Any

from app import prompts
from app.tools.web_search import (
    WEB_SEARCH_TOOL, MalformedSearchArguments, SearchRequest, SearchResult, WebSearch, WebSearchError,
)
from app.upstreams.llm_pool import LLMPool, PoolError


MAX_TOOL_CALLS = 4
REPLY_TIMEOUT_S = 60
FINAL_REPLY_RESERVE_S = 20
SEARCH_TIMEOUT_S = 8


@dataclass
class SpokenReply:
    response_id: str
    user: dict[str, str]
    tool_activity: list[dict[str, Any]]
    segments: list[str] = field(default_factory=list)
    played_through: int = 0
    audio_finished: bool = False
    audio_failed: bool = False
    text_chunks: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ChatTurn:
    user: str
    assistant: str
    model: str
    tool_activity: list[dict[str, Any]]
    interrupted: bool = False


@dataclass
class Conversation:
    messages: list[dict[str, str]] = field(default_factory=list)
    web_search: WebSearch | None = field(default=None, kw_only=True)
    model: str = field(default="", kw_only=True)
    save_turn: Callable[[ChatTurn], None] | None = field(default=None, kw_only=True)
    playback: SpokenReply | None = field(default=None, init=False)
    last_activity: float = field(default_factory=monotonic, init=False)
    voice_connections: int = field(default=0, init=False)
    _interrupted: set[int] = field(default_factory=set, init=False)
    _replying: bool = field(default=False, init=False)

    @property
    def active(self) -> bool:
        return self.voice_connections > 0 or self._replying or self.playback is not None

    def idle_before(self, cutoff: float) -> bool:
        return self.last_activity < cutoff and not self.active

    def restore(self, turns: Iterable[ChatTurn]) -> None:
        for turn in turns:
            self._append_history(turn)

    def _append_history(self, turn: ChatTurn) -> None:
        self.messages.extend((
            {"role": "user", "content": turn.user},
            {"role": "assistant", "content": turn.assistant},
        ))
        if turn.interrupted:
            self._interrupted.add(len(self.messages) - 1)

    def _commit(
        self, user: str, assistant: str, activity: list[dict[str, Any]], *, interrupted: bool = False,
    ) -> None:
        turn = ChatTurn(user, assistant, self.model, activity, interrupted)
        if self.save_turn is not None:
            self.save_turn(turn)
        self._append_history(turn)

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
        self.playback = None
        self._commit(playback.user["content"], text, playback.tool_activity, interrupted=interrupted)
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
            {**message, "content": f"{message['content']}\n\n{prompts.INTERRUPTED_MARKER}".strip()}
            if index in self._interrupted else message
            for index, message in enumerate(self.messages)
        ]
        clock = datetime.now().astimezone().isoformat(timespec="seconds")
        messages.append({**user, "content": prompts.DEFAULT_TURN_CLOCK_TEMPLATE.format(
            clock=clock, text=text,
        )})
        chunks = []
        tool_activity: list[dict[str, Any]] = []

        def remember_tool(event: dict[str, Any]) -> dict[str, Any]:
            tool_activity.append(event)
            return event

        if response_id is not None:
            self.playback = SpokenReply(response_id, user, tool_activity, text_chunks=chunks)
        search = self.web_search
        market_instructions = ""
        if search is not None and search.market:
            market_instructions = prompts.DEFAULT_SHOPPING_MARKET_TEMPLATE.format(market=search.market)
        try:
            loop = asyncio.get_running_loop()
            deadline = search_deadline = None
            remaining_calls = MAX_TOOL_CALLS
            seen_ids: set[str] = set()
            next_source = 1
            while True:
                can_search = (
                    search is not None and remaining_calls > 0
                    and (search_deadline is None or loop.time() < search_deadline)
                )
                tools = [WEB_SEARCH_TOOL] if can_search else []
                citation_instructions = ""
                if search is not None:
                    if spoken:
                        citation_instructions = prompts.DEFAULT_VOICE_SEARCH_CITATIONS
                    elif self.messages and next_source == 1:
                        citation_instructions = prompts.DEFAULT_TEXT_FOLLOW_UP_CITATIONS
                    else:
                        citation_instructions = prompts.DEFAULT_TEXT_SEARCH_CITATIONS
                instructions = (
                    (prompts.DEFAULT_WEB_SEARCH_INSTRUCTIONS if tools else "")
                    + citation_instructions + market_instructions
                )
                if search is not None and not tools:
                    instructions += prompts.DEFAULT_SEARCH_FINISHED_INSTRUCTIONS
                calls = []
                round_chunks = []
                upstream = pool.stream_reply(
                    messages,
                    model=self.model or None,
                    spoken=spoken,
                    interrupted=bool(self._interrupted),
                    tools=tools,
                    tool_instructions=instructions,
                )
                try:
                    async with aclosing(upstream) as events:
                        while True:
                            delta_deadline = search_deadline if tools and not round_chunks else deadline
                            if delta_deadline is not None and loop.time() >= delta_deadline:
                                raise TimeoutError
                            async with asyncio.timeout_at(delta_deadline):
                                chunk = await anext(events, None)
                            if chunk is None:
                                break
                            if not isinstance(chunk, str):
                                calls = chunk
                                break
                            round_chunks.append(chunk)
                            chunks.append(chunk)
                            yield {"type": "delta", "text": chunk}
                except TimeoutError:
                    if deadline is None or not tools or round_chunks or loop.time() >= deadline:
                        raise
                    remaining_calls = 0
                    continue

                if not calls:
                    break
                if search is None or not tools:
                    raise PoolError("llm-pool requested an unavailable tool.")
                batch = []
                for index, call in enumerate(calls):
                    call_id, arguments = self._web_search_call(call)
                    if call_id in seen_ids:
                        raise PoolError("llm-pool repeated a tool call ID.")
                    seen_ids.add(call_id)
                    activity = {"type": "tool_call", "id": call_id, "name": WEB_SEARCH_TOOL["function"]["name"]}
                    try:
                        request = search.prepare(arguments)
                    except MalformedSearchArguments as exc:
                        yield remember_tool({**activity, "status": "failed", "error": str(exc)})
                        raise PoolError(str(exc)) from exc
                    except WebSearchError as exc:
                        batch.append((activity, None, str(exc)))
                    else:
                        if index >= remaining_calls:
                            batch.append((activity, None, "The search budget for this reply was reached."))
                        else:
                            batch.append((activity, request, None))

                if search_deadline is None:
                    deadline = loop.time() + REPLY_TIMEOUT_S
                    search_deadline = deadline - FINAL_REPLY_RESERVE_S
                round_text = "".join(round_chunks)
                if round_text.strip():
                    chunks.append("\n\n")
                    yield {"type": "delta", "text": "\n\n"}
                remaining_calls = max(0, remaining_calls - len(batch))

                tasks = {}
                results = {}
                try:
                    for activity, request, error in batch:
                        call_id = activity["id"]
                        if request is None:
                            results[call_id] = {"error": error}
                            yield remember_tool({**activity, "status": "failed", "error": error})
                        else:
                            tasks[call_id] = asyncio.create_task(self._run_search(search, request, search_deadline))
                            yield remember_tool({
                                **activity, "status": "started",
                                "arguments": request.arguments, "query": request.query,
                            })

                    # Keep citation numbers in call order even if searches finish out of order.
                    for activity, _, _ in batch:
                        call_id = activity["id"]
                        if call_id not in tasks:
                            continue
                        sources, error = await tasks[call_id]
                        if error is not None:
                            results[call_id] = {"error": error}
                            yield remember_tool({**activity, "status": "failed", "error": error})
                        else:
                            results[call_id] = {"results": [
                                {"number": index, **asdict(source)}
                                for index, source in enumerate(sources, next_source)
                            ]}
                            next_source += len(sources)
                            yield remember_tool({**activity, "status": "completed", "sources": [
                                {"title": source.title, "url": source.url} for source in sources
                            ]})
                finally:
                    if tasks:
                        for task in tasks.values():
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks.values(), return_exceptions=True)

                messages.append({"role": "assistant", "content": round_text, "tool_calls": calls})
                messages.extend({
                    "role": "tool", "tool_call_id": call["id"],
                    "content": json.dumps(results[call["id"]], ensure_ascii=False),
                } for call in calls)

            reply = "".join(chunks)
            if not reply.strip():
                raise PoolError("The model returned an empty reply.")
            if response_id is None:
                self._commit(text, reply, tool_activity)
            terminal = {"type": "done"}
        except (asyncio.CancelledError, GeneratorExit):
            partial = "".join(chunks)
            if response_id is None and spoken and partial.strip():
                self._commit(text, partial, tool_activity, interrupted=True)
            raise
        except (PoolError, TimeoutError) as exc:
            if response_id is not None:
                self.playback = None
            message = "The reply took too long." if isinstance(exc, TimeoutError) else str(exc)
            terminal = {"type": "error", "message": message}
        finally:
            self._replying = False
            self.last_activity = monotonic()

        yield terminal

    @staticmethod
    async def _run_search(
        search: WebSearch, request: SearchRequest, deadline: float,
    ) -> tuple[list[SearchResult], str | None]:
        now = asyncio.get_running_loop().time()
        if now >= deadline:
            return [], "The search timed out."
        try:
            async with asyncio.timeout_at(min(deadline, now + SEARCH_TIMEOUT_S)):
                return await search.search(request), None
        except TimeoutError:
            return [], "The search timed out."
        except WebSearchError as exc:
            return [], str(exc)

    @staticmethod
    def _web_search_call(call: dict[str, Any]) -> tuple[str, str]:
        try:
            function = call["function"]
            call_id, arguments = call["id"], function["arguments"]
            if (
                call["type"] == "function"
                and function["name"] == WEB_SEARCH_TOOL["function"]["name"]
                and isinstance(call_id, str)
                and call_id.strip()
                and isinstance(arguments, str)
            ):
                return call_id, arguments
        except (KeyError, TypeError):
            pass
        raise PoolError("llm-pool requested an invalid web search.")
