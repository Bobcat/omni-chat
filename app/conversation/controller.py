import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing
import json
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from typing import Any

from app import prompts
from app.config import LIMITS, TOOL_HISTORY_MODE
from app.conversation.instructions import reply_instructions
from app.conversation.model import ChatTurn, ToolOutcome
from app.tools.contract import MalformedToolArguments, ReplyTool, ToolError
from app.upstreams.llm.client import LLMPool, PoolError


REPLY_TIMEOUT_S = LIMITS.reply_timeout_s
FINAL_REPLY_RESERVE_S = LIMITS.final_reply_reserve_s


@dataclass
class SpokenReply:
    response_id: str
    turn: ChatTurn
    segments: list[tuple[int, str]] = field(default_factory=list)
    played_through: int = 0
    audio_finished: bool = False
    audio_failed: bool = False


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
        return [message for turn in self.turns for message in turn.history(mode)]

    def _commit(self, turn: ChatTurn) -> None:
        if turn.status == "interrupted" and not turn.assistant.strip() and not turn.tool_outcomes:
            return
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
    ) -> ChatTurn | None:
        playback = self.playback
        if playback is None or playback.response_id != response_id:
            return None
        self.playback = None
        turn = playback.turn
        if not (text_only or playback.audio_failed):
            played = playback.segments[:playback.played_through]
            for step in turn.rounds:
                if "message" in step:
                    spoken = " ".join(piece for number, piece in played if number == step["number"])
                    turn.messages[step["message"]]["content"] = spoken
        if interrupted and turn.status != "failed":
            turn.status = "interrupted"
        self._commit(turn)
        return turn

    async def reply(
        self,
        pool: LLMPool,
        text: str,
        *,
        spoken: bool = False,
        response_id: str | None = None,
        handlers: Iterable[ReplyTool] = (),
        controls: dict[str, str | bool | int] | None = None,
        public: bool = False,
        trace_pool: bool = False,
        request_id: str | None = None,
        uploads: list[str] | None = None,
        charge: Callable[[object], None] | None = None,
        on_unsaved_stop: Callable[[str], None] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        if self._reply_done is not None or self.playback is not None:
            yield {"type": "error", "message": "A reply is already in progress."}
            return

        self._reply_done = asyncio.Event()
        user = {"role": "user", "content": text}
        mode = TOOL_HISTORY_MODE
        messages = self._model_history(mode)
        interrupted = any(turn.status == "interrupted" for turn in self.turns)
        clock = datetime.now().astimezone().isoformat(timespec="seconds")
        context = prompts.DEFAULT_TURN_CLOCK_TEMPLATE.format(clock=clock)
        if uploads:
            context += prompts.UPLOAD_NOTICE + "".join(f"\n- /input/{name}" for name in uploads)
        messages.extend([
            {"role": "system", "content": context},
            user,
        ])
        turn = ChatTurn([user], self.model, request_id=request_id, mode=mode, public=public)
        discard_on_stop = False
        pool_trace: list[dict[str, Any]] = []
        stream_options: dict[str, Any] = {"trace": pool_trace} if trace_pool else {}
        if not spoken:
            stream_options["with_context_usage"] = True

        def remember_tool(event: dict[str, Any]) -> dict[str, Any]:
            if charge:
                charge(event)
            turn.tool_activity.append(event)
            return event

        if response_id is not None:
            self.playback = SpokenReply(response_id, turn)
        handlers = {handler.definition["function"]["name"]: handler for handler in handlers}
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
                step = {"number": round_number, "status": "running"}
                turn.rounds.append(step)
                streamed_reasoning = False
                yield {"type": "model_round", "round": round_number}
                upstream = pool.stream_reply(
                    messages,
                    model=self.model or None,
                    tools=tools,
                    instructions=reply_instructions(
                        spoken=spoken, interrupted=interrupted, tools_closed=tools_closed,
                        handlers=handlers,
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
                                    if charge and not streamed_reasoning:
                                        charge(round_reasoning)
                                elif chunk["type"] == "reasoning_delta":
                                    streamed_reasoning = True
                                    yield {**chunk, "round": round_number}
                                else:
                                    yield chunk
                                continue
                            if not isinstance(chunk, str):
                                calls = chunk
                                break
                            round_chunks.append(chunk)
                            yield {"type": "delta", "text": chunk}
                except TimeoutError:
                    if deadline is None or not tools or round_chunks or loop.time() >= deadline:
                        raise
                    step["status"] = "timeout"
                    tools_closed = True
                    continue
                finally:
                    round_text = "".join(round_chunks)
                    if calls or round_text:
                        step["message"] = len(turn.messages)
                        turn.messages.append({"role": "assistant", "content": round_text})

                if not calls:
                    step["status"] = "completed"
                    break
                if round_text.strip():
                    yield {"type": "delta", "text": "\n\n"}

                parsed_calls = [self._tool_call(call) for call in calls]
                if mode in ("full", "placeholder"):
                    turn.messages[-1]["tool_calls"] = [
                        {"id": key, "type": "function", "function": {"name": name, "arguments": arguments}}
                        for key, name, arguments in parsed_calls
                    ]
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
                        turn.tool_outcomes.append(ToolOutcome(
                            name=name, call_id=call_id, round=round_number, outcome="failed",
                        ))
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
                    results[call_id] = content
                    outcomes[call_id] = outcome
                    if charge:
                        charge(content)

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
                        try:
                            if task.done() and not task.cancelled():
                                finish(activity, handler)
                            elif prepared.publication == "unknown":
                                error = "Tool call was cancelled."
                                record(call_id, {"error": error, "files": "unknown"}, "cancelled")
                                remember_tool({**activity, "status": "failed", "error": error})
                        except PoolError:
                            discard_on_stop = True
                            break
                    raise
                finally:
                    for activity, _, prepared, _ in batch:
                        key, name = activity["id"], activity["name"]
                        if key not in results:
                            continue
                        outcome = ToolOutcome(name=name if name in handlers else "unknown_tool",
                                              call_id=key, round=round_number, outcome=outcomes[key])
                        if prepared and prepared.publication:
                            outcome["files"] = prepared.publication
                        turn.tool_outcomes.append(outcome)
                        if mode == "full":
                            turn.messages.append({"role": "tool", "tool_call_id": key, "content": results[key]})
                    if tasks:
                        for task in tasks.values():
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks.values(), return_exceptions=True)

                step["status"] = "completed"
                messages.append({
                    "role": "assistant", "content": round_text, "tool_calls": calls,
                    **({"reasoning_content": round_reasoning} if round_reasoning is not None else {}),
                })
                messages.extend({
                    "role": "tool", "tool_call_id": call["id"],
                    "content": results[call["id"]],
                } for call in calls)

            if not turn.assistant.strip():
                raise PoolError("The model returned an empty reply.")
            terminal = {"type": "done"}
        except (asyncio.CancelledError, GeneratorExit):
            turn.status = "interrupted"
            if turn.rounds and turn.rounds[-1]["status"] == "running":
                turn.rounds[-1]["status"] = "interrupted"
            if response_id is None and not discard_on_stop:
                try:
                    self._commit(turn)
                except PoolError:
                    # Cancellation has no terminal event to carry the failed save.
                    if on_unsaved_stop:
                        on_unsaved_stop(turn.files or "unchanged")
            raise
        except (PoolError, TimeoutError) as exc:
            turn.status = "failed"
            if turn.rounds:
                turn.rounds[-1]["status"] = "failed"
            turn.error_code = ("timeout" if isinstance(exc, TimeoutError)
                               else "context_limit_exceeded" if getattr(exc, "code", None) == "context_limit_exceeded"
                               else "model_error")
            message = "The reply took too long." if isinstance(exc, TimeoutError) else str(exc)
            terminal = {"type": "error", "message": message}
            if code := getattr(exc, "code", None):
                terminal["code"] = code
        finally:
            self._reply_done.set()
            self._reply_done = None
            self.last_activity = monotonic()

        try:
            if terminal.get("code") == "temporary_limit":
                terminal.update(unsaved=True, files=turn.files or "unchanged")
            elif response_id is None:
                self._commit(turn)
            elif turn.status == "failed":
                self.finish_playback(response_id, interrupted=False)
                terminal["text"] = turn.assistant
            if turn.id is not None:
                terminal["turn_id"] = turn.id
            if turn.status == "failed" and turn.id is not None:
                terminal.update(code=turn.error_code, files=turn.files)
        except PoolError as exc:
            terminal = {"type": "error", "message": str(exc), "code": getattr(exc, "code", "save_failed"),
                        "unsaved": True, "files": turn.files or "unchanged"}
            if response_id is not None:
                terminal.update(response_id=response_id, text=turn.assistant)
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
