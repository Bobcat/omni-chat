import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing, suppress
import json
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from typing import Any

from app import prompts
from app.config import LIMITS, TOOL_HISTORY_MODE
from app.conversation.instructions import reply_instructions
from app.conversation.model import ChatTurn, ToolOutcome, ToolRound
from app.tools.contract import MalformedToolArguments, ReplyTool, ToolError
from app.upstreams.llm.client import LLMPool, PoolError


REPLY_TIMEOUT_S = LIMITS.reply_timeout_s
FINAL_REPLY_RESERVE_S = LIMITS.final_reply_reserve_s


@dataclass
class SpokenReply:
    response_id: str
    user: dict[str, str]
    tool_activity: list[dict[str, Any]]
    tool_outcomes: list[ToolOutcome]
    tool_rounds: list[ToolRound]
    segments: list[tuple[int, str]] = field(default_factory=list)
    played_through: int = 0
    audio_finished: bool = False
    audio_failed: bool = False
    text_chunks: list[str] = field(default_factory=list)


@dataclass
class Conversation:
    turns: list[ChatTurn] = field(default_factory=list)
    model: str = field(default="", kw_only=True)
    save_turn: Callable[[ChatTurn], None] | None = field(default=None, kw_only=True)
    playback: SpokenReply | None = field(default=None, init=False)
    last_activity: float = field(default_factory=monotonic, init=False)
    voice_connections: int = field(default=0, init=False)
    _reply_done: asyncio.Event | None = field(default=None, init=False)

    @property
    def active(self) -> bool:
        return self.voice_connections > 0 or self._reply_done is not None or self.playback is not None

    async def wait_for_reply(self) -> None:
        if self._reply_done is not None:
            await self._reply_done.wait()

    def idle_before(self, cutoff: float) -> bool:
        return self.last_activity < cutoff and not self.active

    @property
    def next_source(self) -> int:
        highest = 0
        for turn in self.turns:
            # Older replies used the position in that reply's source list.
            sources = (source for event in turn.tool_activity for source in event.get("sources", ()))
            for position, source in enumerate(sources, 1):
                highest = max(highest, source.get("number", position))
        return highest + 1

    def _model_history(self, mode: str) -> list[dict[str, Any]]:
        messages = []
        for turn in self.turns:
            messages.append({"role": "user", "content": turn.user})
            text = turn.assistant
            if mode in ("full", "placeholder"):
                outcomes = iter(turn.tool_outcomes)
                for batch in turn.tool_rounds:
                    size = batch["text_length"]
                    messages.append({"role": "assistant", "content": text[:size], "tool_calls": batch["calls"]})
                    text = text[size + batch["separator_length"]:]
                    for index, call in enumerate(batch["calls"]):
                        status = next(outcomes)["outcome"]
                        content = (batch["results"][index] if mode == "full" and batch["results"]
                                   else prompts.TOOL_PLACEHOLDER.format(status=status))
                        messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
            if turn.interrupted:
                text = f"{text.rstrip()}\n\n{prompts.INTERRUPTED_MARKER}".strip()
            if mode == "minimal" and turn.tool_outcomes:
                summary = ", ".join(f"{item['name']} ({item['outcome']})" for item in turn.tool_outcomes)
                text = f"[Tools used: {summary}]\n\n{text}"
            messages.append({"role": "assistant", "content": text})
        return messages

    def _commit(
        self, user: str, assistant: str, activity: list[dict[str, Any]], outcomes: list[ToolOutcome],
        rounds: list[ToolRound], *,
        interrupted: bool = False, request_id: str | None = None,
    ) -> None:
        if interrupted and not assistant.strip() and not outcomes:
            return
        turn = ChatTurn(user, assistant, self.model, activity, interrupted,
                        request_id=request_id, tool_outcomes=outcomes, tool_rounds=rounds)
        if self.save_turn is not None:
            self.save_turn(turn)
        self.turns.append(turn)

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
            played = playback.segments[:playback.played_through]
            text = " ".join(piece for _, piece in played)
            for batch in playback.tool_rounds:
                spoken = " ".join(piece for number, piece in played if number == batch["number"])
                batch.update(text_length=len(spoken), separator_length=int(bool(spoken)))
        self.playback = None
        self._commit(playback.user["content"], text, playback.tool_activity, playback.tool_outcomes,
                     playback.tool_rounds, interrupted=interrupted)
        return text

    async def reply(
        self,
        pool: LLMPool,
        text: str,
        *,
        spoken: bool = False,
        response_id: str | None = None,
        handlers: Iterable[ReplyTool] = (),
        controls: dict[str, str | bool | int] | None = None,
        trace_pool: bool = False,
        request_id: str | None = None,
        uploads: list[str] | None = None,
        charge: Callable[[object], None] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        if self._reply_done is not None or self.playback is not None:
            yield {"type": "error", "message": "A reply is already in progress."}
            return

        self._reply_done = asyncio.Event()
        user = {"role": "user", "content": text}
        mode = TOOL_HISTORY_MODE
        messages = self._model_history(mode)
        interrupted = any(turn.interrupted for turn in self.turns)
        clock = datetime.now().astimezone().isoformat(timespec="seconds")
        context = prompts.DEFAULT_TURN_CLOCK_TEMPLATE.format(clock=clock)
        if uploads:
            context += prompts.UPLOAD_NOTICE + "".join(f"\n- /input/{name}" for name in uploads)
        messages.extend([
            {"role": "system", "content": context},
            user,
        ])
        chunks = []
        tool_activity: list[dict[str, Any]] = []
        tool_outcomes: list[ToolOutcome] = []
        tool_rounds: list[ToolRound] = []
        discard_on_stop = False
        pool_trace: list[dict[str, Any]] = []
        stream_options: dict[str, Any] = {"trace": pool_trace} if trace_pool else {}
        if not spoken:
            stream_options["with_context_usage"] = True

        def remember_tool(event: dict[str, Any]) -> dict[str, Any]:
            if charge:
                charge(event)
            tool_activity.append(event)
            return event

        if response_id is not None:
            self.playback = SpokenReply(response_id, user, tool_activity, tool_outcomes, tool_rounds, text_chunks=chunks)
        handlers = {handler.definition["function"]["name"]: handler for handler in handlers}
        file_access = any(handler.file_access for handler in handlers.values())
        try:
            loop = asyncio.get_running_loop()
            deadline = tool_deadline = None
            tools_closed = False
            seen_ids: set[str] = set()
            round_number = 0
            while True:
                tools_closed |= tool_deadline is not None and loop.time() >= tool_deadline
                offered = {} if tools_closed else {
                    name: handler for name, handler in handlers.items()
                    if not seen_ids or handler.available
                }
                tools_closed |= bool(seen_ids) and not offered
                tools = [handler.definition for handler in offered.values()]
                calls = []
                round_chunks = []
                round_reasoning = None
                round_number += 1
                yield {"type": "model_round", "round": round_number}
                upstream = pool.stream_reply(
                    messages,
                    model=self.model or None,
                    tools=tools,
                    instructions=reply_instructions(
                        spoken=spoken, interrupted=interrupted, tools_closed=tools_closed,
                        file_access=file_access,
                    ),
                    **(controls or {}),
                    **stream_options,
                )
                try:
                    async with aclosing(upstream) as events:
                        while True:
                            delta_deadline = tool_deadline if tools and not round_chunks else deadline
                            if delta_deadline is not None and loop.time() >= delta_deadline:
                                raise TimeoutError
                            async with asyncio.timeout_at(delta_deadline):
                                chunk = await anext(events, None)
                            if chunk is None:
                                break
                            if charge and (not isinstance(chunk, dict) or chunk.get("type") == "reasoning_delta"):
                                charge(chunk["text"] if isinstance(chunk, dict) else chunk)
                            if isinstance(chunk, dict):
                                if chunk["type"] == "model_reasoning":
                                    round_reasoning = chunk["text"]
                                elif chunk["type"] == "reasoning_delta":
                                    yield {**chunk, "round": round_number}
                                else:
                                    yield chunk
                                continue
                            if not isinstance(chunk, str):
                                calls = chunk
                                break
                            round_chunks.append(chunk)
                            chunks.append(chunk)
                            yield {"type": "delta", "text": chunk}
                except TimeoutError:
                    if deadline is None or not tools or round_chunks or loop.time() >= deadline:
                        raise
                    tools_closed = True
                    continue

                if not calls:
                    break
                round_text = "".join(round_chunks)
                if round_text.strip():
                    if charge:
                        charge("\n\n")
                    chunks.append("\n\n")
                    yield {"type": "delta", "text": "\n\n"}

                parsed_calls = [self._tool_call(call) for call in calls]
                reject_batch = any(name not in offered for _, name, _ in parsed_calls)
                if reject_batch:
                    if not seen_ids or tools_closed:
                        raise PoolError("llm-pool requested an unavailable tool.")
                    # Return a result for the rejected call before asking for the answer.
                    tools_closed = True

                batch = []
                for call_id, name, arguments in parsed_calls:
                    if call_id in seen_ids:
                        raise PoolError("llm-pool repeated a tool call ID.")
                    seen_ids.add(call_id)
                    activity = {"type": "tool_call", "id": call_id, "name": name, "round": round_number}
                    if reject_batch:
                        batch.append((activity, None, None, ToolError("No tools are available for the rest of this reply.")))
                        continue
                    handler = offered[name]
                    try:
                        prepared = handler.prepare(arguments)
                    except MalformedToolArguments as exc:
                        yield remember_tool({**activity, "status": "failed", "error": str(exc)})
                        raise PoolError(str(exc)) from exc
                    except ToolError as exc:
                        batch.append((activity, handler, None, exc))
                    else:
                        batch.append((activity, handler, prepared, None))

                if tool_deadline is None:
                    deadline = loop.time() + REPLY_TIMEOUT_S
                    tool_deadline = deadline - FINAL_REPLY_RESERVE_S

                tasks = {}
                results = {}
                outcomes = {}

                def record(call_id, payload, outcome):
                    content = json.dumps(payload, ensure_ascii=False)
                    if charge:
                        charge(content)
                    results[call_id] = content
                    outcomes[call_id] = outcome

                def finish(activity, handler):
                    call_id = activity["id"]
                    try:
                        result = handler.finish(tasks[call_id].result())
                    except ToolError as exc:
                        payload = {"error": str(exc)}
                        if exc.diagnostic is not None:
                            payload["diagnostic"] = exc.diagnostic
                        if exc.files is not None:
                            payload["files"] = exc.files
                        record(call_id, payload, exc.outcome)
                        event = remember_tool({**activity, "status": "failed", "error": str(exc)})
                        if trace_pool and exc.diagnostic is not None:
                            event = {**event, "diagnostic": exc.diagnostic}
                        return event
                    record(call_id, result.payload, result.outcome)
                    return remember_tool({**activity, "status": "completed", **result.activity})

                try:
                    for activity, _, prepared, error in batch:
                        call_id = activity["id"]
                        if prepared is None:
                            record(call_id, {"error": str(error)}, error.outcome)
                            yield remember_tool({**activity, "status": "failed", "error": str(error)})
                        else:
                            tasks[call_id] = asyncio.create_task(prepared.run(tool_deadline))
                            yield remember_tool({
                                **activity, "status": "waiting" if prepared.ready is not None else "started",
                                **prepared.activity,
                            })

                    for activity, handler, prepared, _ in batch:
                        call_id = activity["id"]
                        if call_id not in tasks:
                            continue
                        assert handler is not None
                        assert prepared is not None
                        if prepared.ready is not None:
                            admitted = asyncio.create_task(prepared.ready.wait())
                            try:
                                await asyncio.wait((tasks[call_id], admitted), return_when=asyncio.FIRST_COMPLETED)
                            finally:
                                admitted.cancel()
                                await asyncio.gather(admitted, return_exceptions=True)
                            if prepared.ready.is_set():
                                yield remember_tool({**activity, "status": "started"})
                        if not tasks[call_id].done():
                            await asyncio.wait((tasks[call_id],))
                        yield finish(activity, handler)
                except (asyncio.CancelledError, GeneratorExit):
                    # A later task can already have a result while we wait for the first.
                    for activity, handler, prepared, _ in batch:
                        call_id = activity["id"]
                        task = tasks.get(call_id)
                        if call_id in results or task is None:
                            continue
                        if task.done() and not task.cancelled():
                            try:
                                finish(activity, handler)
                            except PoolError:
                                discard_on_stop = True
                                break
                        elif prepared.save_started is not None and prepared.save_started.is_set():
                            error = "Tool call was cancelled."
                            record(call_id, {"error": error, "files": "unknown"}, "cancelled")
                            remember_tool({**activity, "status": "failed", "error": error})
                    raise
                finally:
                    pairs = [call for call in parsed_calls if call[0] in results]
                    tool_outcomes.extend(
                        ToolOutcome(name=name if name in handlers else "unknown_tool", outcome=outcomes[call_id])
                        for call_id, name, _ in pairs
                    )
                    if pairs and mode in ("placeholder", "full"):
                        tool_rounds.append(ToolRound(
                            number=round_number, text_length=len(round_text),
                            separator_length=2 if round_text.strip() else 0,
                            calls=[{"id": call_id, "type": "function",
                                    "function": {"name": name, "arguments": arguments}}
                                   for call_id, name, arguments in pairs],
                            results=[results[call_id] for call_id, _, _ in pairs] if mode == "full" else [],
                        ))
                    if tasks:
                        for task in tasks.values():
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks.values(), return_exceptions=True)

                messages.append({
                    "role": "assistant", "content": round_text, "tool_calls": calls,
                    **({"reasoning_content": round_reasoning} if round_reasoning is not None else {}),
                })
                messages.extend({
                    "role": "tool", "tool_call_id": call["id"],
                    "content": results[call["id"]],
                } for call in calls)

            reply = "".join(chunks)
            if not reply.strip():
                raise PoolError("The model returned an empty reply.")
            if response_id is None:
                self._commit(text, reply, tool_activity, tool_outcomes, tool_rounds, request_id=request_id)
            terminal = {"type": "done"}
        except (asyncio.CancelledError, GeneratorExit):
            if response_id is None and not discard_on_stop:
                with suppress(PoolError):
                    self._commit(text, "".join(chunks), tool_activity, tool_outcomes, tool_rounds,
                                 interrupted=True, request_id=request_id)
            raise
        except (PoolError, TimeoutError) as exc:
            if response_id is not None:
                self.playback = None
            message = "The reply took too long." if isinstance(exc, TimeoutError) else str(exc)
            terminal = {"type": "error", "message": message}
            if code := getattr(exc, "code", None):
                terminal["code"] = code
        finally:
            self._reply_done.set()
            self._reply_done = None
            self.last_activity = monotonic()

        if pool_trace:
            yield {"type": "pool_trace", "exchanges": pool_trace}
        yield terminal

    @staticmethod
    def _tool_call(call: dict[str, Any]) -> tuple[str, str, str]:
        try:
            function = call["function"]
            call_id, name, arguments = call["id"], function["name"], function["arguments"]
            if (
                call["type"] == "function"
                and isinstance(name, str)
                and name.strip()
                and isinstance(call_id, str)
                and call_id.strip()
                and isinstance(arguments, str)
            ):
                return call_id, name, arguments
        except (KeyError, TypeError):
            pass
        raise PoolError("llm-pool requested an invalid tool call.")
