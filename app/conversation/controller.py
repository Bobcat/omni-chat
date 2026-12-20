import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing
import json
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from typing import Any

from app import prompts
from app.config import LIMITS
from app.conversation.instructions import reply_instructions
from app.conversation.model import ChatTurn
from app.tools.contract import Deferred, MalformedToolArguments, ReplyTool, ToolError
from app.upstreams.llm.client import LLMPool, PoolError


REPLY_TIMEOUT_S = LIMITS.reply_timeout_s
FINAL_REPLY_RESERVE_S = LIMITS.final_reply_reserve_s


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


@dataclass
class Conversation:
    messages: list[dict[str, Any]] = field(default_factory=list)
    model: str = field(default="", kw_only=True)
    save_turn: Callable[[ChatTurn], None] | None = field(default=None, kw_only=True)
    playback: SpokenReply | None = field(default=None, init=False)
    last_activity: float = field(default_factory=monotonic, init=False)
    voice_connections: int = field(default=0, init=False)
    _interrupted: set[int] = field(default_factory=set, init=False)
    _reply_done: asyncio.Event | None = field(default=None, init=False)

    @property
    def active(self) -> bool:
        return self.voice_connections > 0 or self._reply_done is not None or self.playback is not None

    async def wait_for_reply(self) -> None:
        if self._reply_done is not None:
            await self._reply_done.wait()

    def idle_before(self, cutoff: float) -> bool:
        return self.last_activity < cutoff and not self.active

    def restore(self, turns: Iterable[ChatTurn]) -> None:
        for turn in turns:
            self._append_history(turn)

    def _append_history(self, turn: ChatTurn, model_reply: list[dict[str, Any]] | None = None) -> None:
        self.messages.append({"role": "user", "content": turn.user})
        if model_reply is None:
            self.messages.append({"role": "assistant", "content": turn.assistant})
        else:
            self.messages.extend(model_reply)
        if turn.interrupted:
            self._interrupted.add(len(self.messages) - 1)

    def _commit(
        self, user: str, assistant: str, activity: list[dict[str, Any]], *,
        interrupted: bool = False, model_reply: list[dict[str, Any]] | None = None, file_ids: tuple[str, ...] = (),
        save_turn: Callable[[ChatTurn], None] | None = None,
    ) -> None:
        turn = ChatTurn(user, assistant, self.model, activity, interrupted, file_ids=file_ids)
        persist = save_turn or self.save_turn
        if persist is not None:
            persist(turn)
        self._append_history(turn, model_reply)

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
        handlers: Iterable[ReplyTool] = (),
        turn_notes: str = "",
        finish_deferred: Callable[[ChatTurn], ChatTurn | None] | None = None,
        controls: dict[str, str | bool] | None = None,
        trace_pool: bool = False,
        file_ids: tuple[str, ...] = (),
        save_turn: Callable[[ChatTurn], None] | None = None,
        close_tools: Callable[[], bool] | None = None,
        charge: Callable[[object], None] | None = None,
        extra_instructions: str = "",
    ) -> AsyncGenerator[dict[str, Any], None]:
        if self._reply_done is not None or self.playback is not None:
            yield {"type": "error", "message": "A reply is already in progress."}
            return

        self._reply_done = asyncio.Event()
        user = {"role": "user", "content": text}
        messages: list[dict[str, Any]] = [
            {**message, "content": f"{message['content']}\n\n{prompts.INTERRUPTED_MARKER}".strip()}
            if index in self._interrupted else message
            for index, message in enumerate(self.messages)
        ]
        clock = datetime.now().astimezone().isoformat(timespec="seconds")
        context = prompts.DEFAULT_TURN_CLOCK_TEMPLATE.format(clock=clock)
        if turn_notes:
            context += f"\n{turn_notes}"
        messages.extend([
            {"role": "system", "content": context},
            user,
        ])
        reply_start = len(messages)
        retain_model_reply = True
        chunks = []
        tool_activity: list[dict[str, Any]] = []
        pool_trace: list[dict[str, Any]] = []
        stream_options: dict[str, Any] = {"trace": pool_trace} if trace_pool else {}
        if not spoken:
            stream_options["with_context_usage"] = True

        def remember_tool(event: dict[str, Any]) -> dict[str, Any]:
            if charge:
                charge(event)
            tool_activity.append(event)
            return event

        def finish_accepted() -> bool:
            if finish_deferred is None:
                return False
            accepted = finish_deferred(ChatTurn(text, "".join(chunks), self.model, tool_activity))
            if accepted is None:
                return False
            self._append_history(accepted)
            return True

        if response_id is not None:
            self.playback = SpokenReply(response_id, user, tool_activity, text_chunks=chunks)
        handlers = {handler.definition["function"]["name"]: handler for handler in handlers}
        try:
            loop = asyncio.get_running_loop()
            deadline = tool_deadline = None
            tools_closed = False
            seen_ids: set[str] = set()
            round_number = 0
            while True:
                tools_closed |= tool_deadline is not None and loop.time() >= tool_deadline
                tools_closed |= close_tools is not None and close_tools()
                offered = {} if tools_closed else {
                    name: handler for name, handler in handlers.items()
                    if not seen_ids or handler.available
                }
                tools_closed |= bool(seen_ids) and not offered
                tools = [handler.definition for handler in offered.values()]
                instructions = prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
                if spoken or finish_deferred is not None:
                    tool_instructions = "".join(
                        handler.instructions(name in offered and handler.available)
                        for name, handler in handlers.items()
                    )
                    instructions = reply_instructions(
                        spoken=spoken, interrupted=bool(self._interrupted), additional=tool_instructions,
                    )
                elif self._interrupted:
                    instructions += prompts.DEFAULT_INTERRUPTION_INSTRUCTIONS
                if tools_closed:
                    instructions += prompts.DEFAULT_TOOLS_CLOSED
                calls = []
                round_chunks = []
                round_reasoning = None
                round_number += 1
                yield {"type": "model_round", "round": round_number}
                upstream = pool.stream_reply(
                    messages,
                    model=self.model or None,
                    tools=tools,
                    instructions=instructions + extra_instructions,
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
                        batch.append((activity, None, None, "No tools are available for the rest of this reply."))
                        continue
                    handler = offered[name]
                    try:
                        prepared = handler.prepare(arguments)
                    except MalformedToolArguments as exc:
                        yield remember_tool({**activity, "status": "failed", "error": str(exc)})
                        raise PoolError(str(exc)) from exc
                    except ToolError as exc:
                        batch.append((activity, handler, None, str(exc)))
                    else:
                        batch.append((activity, handler, prepared, None))
                # Keep tool history for the whole turn only if every call
                # opted in after validating its arguments.
                retain_model_reply &= all(
                    prepared is not None and prepared.retain_in_model_history for _, _, prepared, _ in batch
                )

                if tool_deadline is None:
                    deadline = loop.time() + REPLY_TIMEOUT_S
                    tool_deadline = deadline - FINAL_REPLY_RESERVE_S

                tasks = {}
                results = {}
                try:
                    for activity, _, prepared, error in batch:
                        call_id = activity["id"]
                        if prepared is None:
                            results[call_id] = {"error": error}
                            yield remember_tool({**activity, "status": "failed", "error": error})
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
                        try:
                            result = handler.finish(await tasks[call_id])
                        except ToolError as exc:
                            error = str(exc)
                            results[call_id] = {"error": error}
                            if exc.diagnostic is not None:
                                results[call_id]["diagnostic"] = exc.diagnostic
                            event = remember_tool({**activity, "status": "failed", "error": error})
                            if trace_pool and exc.diagnostic is not None:
                                event = {**event, "diagnostic": exc.diagnostic}
                            yield event
                        else:
                            if isinstance(result, Deferred):
                                results[call_id] = {"job_id": result.job_id, "state": result.state}
                                yield remember_tool({**activity, "status": "accepted", "job_id": result.job_id})
                            else:
                                results[call_id] = result.payload
                                yield remember_tool({**activity, "status": "completed", **result.activity})
                finally:
                    if tasks:
                        for task in tasks.values():
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks.values(), return_exceptions=True)

                if charge:
                    charge(results)
                messages.append({
                    "role": "assistant", "content": round_text, "tool_calls": calls,
                    **({"reasoning_content": round_reasoning} if round_reasoning is not None else {}),
                })
                messages.extend({
                    "role": "tool", "tool_call_id": call["id"],
                    "content": json.dumps(results[call["id"]], ensure_ascii=False),
                } for call in calls)

            reply = "".join(chunks)
            accepted = finish_accepted()
            if not reply.strip() and not accepted:
                raise PoolError("The model returned an empty reply.")
            if response_id is None and not accepted:
                model_reply = None
                if retain_model_reply and len(messages) > reply_start:
                    model_reply = messages[reply_start:]
                    for message in model_reply:
                        message.pop("reasoning_content", None)
                    model_reply.append({"role": "assistant", "content": "".join(round_chunks)})
                self._commit(text, reply, tool_activity, model_reply=model_reply, file_ids=file_ids, save_turn=save_turn)
            terminal = {"type": "done"}
        except (asyncio.CancelledError, GeneratorExit):
            partial = "".join(chunks)
            accepted = finish_accepted()
            if not accepted and response_id is None and partial.strip():
                self._commit(text, partial, tool_activity, interrupted=True, file_ids=file_ids, save_turn=save_turn)
            raise
        except (PoolError, TimeoutError) as exc:
            finish_accepted()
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
