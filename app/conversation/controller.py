import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing
import json
from dataclasses import dataclass, field
from time import monotonic
from traceback import clear_frames
from typing import Any

from app import prompts
from app.config import LIMITS, SANDBOX_CHAT_JSON, TOOL_HISTORY_MODE, ChatSettings
from app.conversation.compaction import HistoryIndex, compact, encoded, tokens
from app.conversation.instructions import reply_instructions
from app.conversation.model import ChatJSON, ChatTurn, TurnReasoning, tool_event
from app.tools.contract import MalformedToolArguments, ReplyTool, ToolError
from app.upstreams.llm.client import ContextLimitExceeded, LLMPool, PoolError, output_budget
from app.upstreams.llm.trace import PoolTrace
from app.upstreams.sandbox.client import MAX_CHAT_BYTES


REPLY_TIMEOUT_S = LIMITS.reply_timeout_s
FINAL_REPLY_RESERVE_S = LIMITS.final_reply_reserve_s


def _with_status(message: dict, **fields) -> dict:
    # Live instructions must stay out of saved results and future Full history.
    content = json.dumps({**json.loads(message["content"]), **fields}, ensure_ascii=False)
    return {**message, "content": content}


def default_chat_settings() -> ChatSettings:
    return ChatSettings(tool_history_mode=TOOL_HISTORY_MODE, transcript_access=True)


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
    temporary: bool = field(default=False, kw_only=True)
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
        numbers = (s["number"] for turn in self.turns for event in turn.tool_activity for s in event.get("sources", ()))
        return max(numbers, default=0) + 1

    def _model_history(self, mode: str, full_from=0, linked=False, placeholder_from=0) -> list[dict[str, Any]]:
        return [m for i, t in enumerate(self.turns) if i >= placeholder_from
                for m in t.history("full" if mode == "auto" and i >= full_from else mode, i if linked else None)]

    def _commit(self, turn: ChatTurn) -> bool:
        if turn.status == "interrupted" or turn.error_code == "timeout":
            if turn.assistant.strip() or turn.tool_outcomes:
                turn.status = "interrupted"
            elif turn.status == "interrupted":
                return False
        if self.save_turn is not None:
            self.save_turn(turn)
        self.turns.append(turn)
        return True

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
                if "assistant_message" in step:
                    spoken = " ".join(piece for number, piece in played if number == step["number"])
                    turn.messages[step["assistant_message"]]["content"] = spoken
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
        settings: ChatSettings | None = None,
        file_restriction: str | None = None,
        response_id: str | None = None,
        handlers: Iterable[ReplyTool] = (),
        controls: dict[str, str | bool | int] | None = None,
        public: bool = False,
        trace_pool: bool = False,
        request_id: str | None = None,
        uploads: list[str] | None = None,
        charge: Callable[..., None] | None = None,
        on_saved_stop: Callable[[ChatTurn], None] | None = None,
        on_unsaved_stop: Callable[[str], None] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        if self._reply_done is not None or self.playback is not None:
            yield {"type": "error", "message": "A reply is already in progress."}
            return

        settings = settings or default_chat_settings()
        self._reply_done = asyncio.Event()
        user = {"role": "user", "content": text}
        mode = settings.tool_history_mode
        trace = PoolTrace(mode, 0, settings.transcript_access) if trace_pool else None
        interrupted = any(turn.status == "interrupted" for turn in self.turns)
        controls = dict(controls or {})
        window = controls.pop("context_limit_tokens", None)
        replay = controls.pop("tool_loop_reasoning", "always")
        turn = ChatTurn([user], self.model, uploads=list(uploads or ()), request_id=request_id, mode=mode,
                        public=public, thinking=controls.get("reasoning_effort") or controls.get("thinking"))
        if not self.temporary:
            turn.transcript_access = settings.transcript_access
        blocked = file_restriction if SANDBOX_CHAT_JSON else "server"
        reasoning = TurnReasoning()
        context = prompts.DEFAULT_TURN_CLOCK_TEMPLATE.format(clock=turn.created_at)
        if uploads:
            context += prompts.UPLOAD_NOTICE + "".join(f"\n- /input/{name}" for name in uploads)
        active = [{"role": "system", "content": context}, user]
        auto = mode == "auto"
        if auto:
            turn.context_window = window
            reserve = output_budget(controls.get("max_output_tokens", 4096), turn.thinking)
        omitted = mode not in ("auto", "full") and any(
            t.status != "failed" and any(m["role"] == "tool" for m in t.messages) for t in self.turns
        )
        discard_on_stop = False
        stream_options: dict[str, Any] = {"trace": trace} if trace else {}
        if not spoken:
            stream_options["with_context_usage"] = True

        unstarted = []
        if response_id is not None:
            self.playback = SpokenReply(response_id, turn)
        handlers = {handler.definition["function"]["name"]: handler for handler in handlers}
        try:
            loop = asyncio.get_running_loop()
            deadline = tool_deadline = None
            tools_closed = False
            seen_ids: set[str] = set()
            writer = None
            round_number = 0
            retrying = False
            projection = None
            linked = False
            final_retry = False
            refusals = 0
            tools = [handler.definition for handler in handlers.values()]
            base = reply_instructions(spoken=spoken, interrupted=interrupted, handlers=handlers)
            if auto:
                header = tokens(base + context) + encoded(tools)
            while True:
                tools_closed |= tool_deadline is not None and loop.time() >= tool_deadline
                # A returning runner must wait for the next round's file snapshot.
                unavailable = {name: reason for name, handler in handlers.items()
                               if seen_ids and (reason := handler.unavailable_reason)}
                tools_closed |= bool(seen_ids) and len(unavailable) == len(handlers)
                eligible = not tools_closed and any(
                    handler.file_access and name not in unavailable for name, handler in handlers.items()
                )
                can_read = settings.transcript_access and not blocked and eligible
                if auto:
                    if not round_number:
                        turn.placeholder_from, turn.full_from = await asyncio.to_thread(
                            compact, self.turns, turn, active[1:], header, reserve, can_read,
                        )
                    omitted = bool(turn.full_from)
                chat_json = None
                if not settings.transcript_access:
                    transcript = {"state": "off"}
                elif blocked:
                    transcript = {"state": blocked}
                elif not omitted:
                    transcript = {"state": "nothing_omitted"}
                elif not eligible:
                    transcript = {"state": "no_eligible_tools"}
                else:
                    if writer is None:
                        writer = await asyncio.to_thread(ChatJSON, self.turns, limit=MAX_CHAT_BYTES)
                    reasoning.finish(turn)
                    chat_json = writer.render(turn)
                    linked = chat_json is not None
                    transcript = {"state": "available", "bytes": len(chat_json)} if linked else {"state": "too_large"}
                # Keep the last projection when file tools close. No new snapshot is needed.
                instructions = base + (prompts.CHAT_JSON_INSTRUCTIONS if linked else "")
                key = (turn.full_from, linked, turn.placeholder_from)
                if key != projection:
                    history = self._model_history(mode, *key)
                    index = HistoryIndex(self.turns, turn.placeholder_from, linked).text()
                    projection = key
                    if trace:
                        trace.history = len(history)
                calls = []
                round_chunks = []
                round_reasoning = None
                round_number += 1
                step = {"number": round_number, "status": "running"}
                if tools_closed and replay == "except_when_closed":
                    for message in active:
                        message.pop("reasoning_content", None)
                    replay = "never"
                if auto:
                    if replay == "never" and reasoning.total:
                        step["prior_reasoning_omitted"] = True
                    step["header_tokens"] = header + (tokens(prompts.CHAT_JSON_INSTRUCTIONS) if linked else 0)
                if not self.temporary:
                    step["transcript"] = transcript
                turn.rounds.append(step)
                yield {"type": "model_round", "round": round_number}
                messages = history + active
                if tools_closed:
                    notice = prompts.FINAL_RETRY if final_retry else prompts.DEFAULT_TOOLS_CLOSED
                    messages[-1] = _with_status(messages[-1], tool_status=notice)
                if index:
                    first = 0 if history else 1  # The active question follows the clock.
                    messages[first] = {**messages[first], "content": index + messages[first]["content"]}
                upstream = pool.stream_reply(
                    messages,
                    model=self.model or None,
                    tools=tools,
                    tools_closed=tools_closed,
                    instructions=instructions,
                    round_details=step,
                    **controls,
                    **stream_options,
                )
                try:
                    async with aclosing(upstream) as events:
                        while True:
                            delta_deadline = tool_deadline if not tools_closed and not round_chunks else deadline
                            if delta_deadline is not None and loop.time() >= delta_deadline:
                                raise TimeoutError
                            async with asyncio.timeout_at(delta_deadline):
                                chunk = await anext(events, None)
                            if chunk is None:
                                break
                            if charge and not isinstance(chunk, dict):
                                charge(chunk)
                            if isinstance(chunk, dict):
                                if chunk["type"] == "model_reasoning":
                                    round_reasoning = chunk["text"]
                                    if "reasoning" not in step:
                                        if charge:
                                            charge(round_reasoning)
                                        reasoning.add(step, round_reasoning)
                                elif chunk["type"] == "reasoning_delta":
                                    if charge:
                                        charge(chunk["text"])
                                    reasoning.add(step, chunk["text"])
                                    yield {**chunk, "round": round_number}
                                else:
                                    yield chunk
                                continue
                            if not isinstance(chunk, str):
                                calls = chunk
                                break
                            round_chunks.append(chunk)
                            yield {"type": "delta", "text": chunk}
                except ContextLimitExceeded as exc:
                    if not auto or retrying or round_chunks or "reasoning" in step or exc.emitted:
                        raise
                    boundary = await asyncio.to_thread(
                        compact, self.turns, turn, active[1:], step["header_tokens"], reserve,
                        linked or (can_read and not omitted), retry=True,
                    )
                    if boundary == (turn.placeholder_from, turn.full_from):
                        raise
                    turn.placeholder_from, turn.full_from = boundary
                    retrying = True
                    step["status"] = "context_limit_exceeded"
                    if trace and trace.pending:
                        yield trace.event(step, exc.code)
                    continue
                except TimeoutError:
                    if deadline is None or tools_closed or round_chunks or not tool_deadline <= loop.time() < deadline:
                        raise
                    step["status"] = "timeout"
                    retrying = False
                    tools_closed = True
                    if trace and trace.pending:
                        yield trace.event(step, "timeout")
                    continue
                finally:
                    round_text = "".join(round_chunks)
                    if calls or round_text.strip():
                        step["assistant_message"] = len(turn.messages)
                        turn.messages.append({"role": "assistant", "content": round_text})

                if not calls:
                    if (round_text if tools_closed else turn.assistant).strip():
                        step["status"] = "completed"
                        break
                    if not tools_closed or final_retry:
                        raise PoolError("The model returned an empty reply.")
                    step["status"] = "failed"
                    if trace and trace.pending:
                        yield trace.event(step, "model_error")
                    final_retry = True
                    continue
                parsed_calls = [self._tool_call(call) for call in calls]
                turn.messages[-1]["tool_calls"] = [
                    {"id": key, "type": "function", "function": {"name": name, "arguments": arguments}}
                    for key, name, arguments in parsed_calls
                ]
                step["tools"] = [{"call_id": key, "name": name} for key, name, _ in parsed_calls]
                if trace and trace.pending:
                    yield trace.event(step)
                unknown = any(name not in handlers for _, name, _ in parsed_calls)
                if (unknown and not seen_ids) or final_retry:
                    raise PoolError("llm-pool requested an unavailable tool.")
                final_retry = tools_closed
                # Bound repeated requests for a spent budget while other tools are still open.
                refusals = refusals + 1 if all(name in unavailable for _, name, _ in parsed_calls) else 0
                tools_closed |= unknown or refusals >= 2

                for call_id, _, _ in parsed_calls:
                    if call_id in seen_ids:
                        raise PoolError("llm-pool repeated a tool call ID.")
                    seen_ids.add(call_id)
                if round_text.strip():
                    yield {"type": "delta", "text": "\n\n"}

                batch = []
                for (_, name, arguments), tool in zip(parsed_calls, step["tools"]):
                    if unknown or final_retry:
                        if name not in handlers:
                            tool["unknown"] = True
                        batch.append((tool, None, None, ToolError("No tools are available for the rest of this reply.")))
                        continue
                    handler = handlers[name]
                    try:
                        if name in unavailable:
                            raise ToolError(unavailable[name])
                        prepared = handler.prepare(arguments)
                    except MalformedToolArguments as exc:
                        tool.update(outcome="failed", error=str(exc))
                        raise PoolError(str(exc)) from exc
                    except ToolError as exc:
                        batch.append((tool, handler, None, exc))
                    else:
                        batch.append((tool, handler, prepared, None))

                if tool_deadline is None:
                    deadline = loop.time() + REPLY_TIMEOUT_S
                    tool_deadline = deadline - FINAL_REPLY_RESERVE_S

                tasks = {}
                results = {}

                def record(tool, payload, outcome):
                    content = json.dumps(payload, ensure_ascii=False)
                    results[tool["call_id"]] = content
                    tool["outcome"] = outcome
                    tool["truncated"] = bool(payload.get("truncated"))
                    if charge:
                        charge(content)
                    return tool_event(round_number, tool, payload=payload)

                def finish(tool, handler):
                    call_id = tool["call_id"]
                    try:
                        result = handler.finish(tasks[call_id].result())
                    except ToolError as exc:
                        # Finished calls can retain the chat and file snapshots through chained tracebacks.
                        error = exc
                        while error is not None:
                            clear_frames(error.__traceback__)
                            error = error.__context__
                        payload = {"error": str(exc)}
                        if exc.diagnostic is not None:
                            payload["diagnostic"] = exc.diagnostic
                        if exc.files is not None:
                            payload["files"] = exc.files
                        return record(tool, payload, exc.outcome)
                    return record(tool, result.payload, result.outcome)

                try:
                    for tool, handler, prepared, error in batch:
                        call_id = tool["call_id"]
                        if prepared is None:
                            yield record(tool, {"error": str(error)}, error.outcome)
                        else:
                            if "query" in prepared.activity:
                                tool["query"] = prepared.activity["query"]
                            tasks[call_id] = asyncio.create_task(prepared.timed_run(
                                tool_deadline, tool, chat_json if handler.file_access else None,
                            ))
                            status = "waiting" if prepared.ready is not None else "started"
                            yield tool_event(round_number, tool, status, **prepared.activity)

                    for tool, handler, prepared, _ in batch:
                        call_id = tool["call_id"]
                        if call_id not in tasks:
                            continue
                        assert handler is not None
                        assert prepared is not None
                        if prepared.ready is not None:
                            await asyncio.wait((tasks[call_id], prepared.ready), return_when=asyncio.FIRST_COMPLETED)
                            if prepared.ready.done():
                                yield tool_event(round_number, tool, "started")
                        if not tasks[call_id].done():
                            await asyncio.wait((tasks[call_id],))
                        event = finish(tool, handler)
                        if prepared.file_changes and not self.temporary:
                            event["file_changes"] = prepared.file_changes
                        yield event
                except (asyncio.CancelledError, GeneratorExit, PoolError):
                    # Later calls may already have published files when an earlier result exceeds the limit.
                    for tool, handler, prepared, _ in batch:
                        call_id = tool["call_id"]
                        task = tasks.get(call_id)
                        if call_id in results or task is None:
                            continue
                        try:
                            if task.done() and not task.cancelled():
                                finish(tool, handler)
                            elif prepared.publication == "unknown":
                                tool.update(outcome="cancelled", error="Tool call was cancelled.")
                        except PoolError:
                            discard_on_stop = True
                    raise
                finally:
                    for tool, _, prepared, _ in batch:
                        key = tool["call_id"]
                        tool["files"] = (prepared and prepared.publication) or "unchanged"
                        if key in results:
                            turn.messages.append({"role": "tool", "tool_call_id": key, "content": results[key]})
                    if tasks:
                        for task in tasks.values():
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(*tasks.values(), return_exceptions=True)

                step["status"] = "completed"
                assistant, *tool_messages = turn.messages[step["assistant_message"]:]
                if round_reasoning is not None and replay != "never":
                    assistant = {**assistant, "reasoning_content": round_reasoning}
                retrying = False
                active.append(assistant)
                for message, (_, handler, _, _) in zip(tool_messages, batch, strict=True):
                    active.append(_with_status(message, **handler.budget_status()) if handler else message)

            terminal = {"type": "done"}
        except (asyncio.CancelledError, GeneratorExit):
            reasoning.finish(turn)
            turn.status = "interrupted"
            if turn.rounds and turn.rounds[-1]["status"] == "running":
                turn.rounds[-1]["status"] = "interrupted"
            if discard_on_stop and on_unsaved_stop:
                on_unsaved_stop(turn.files or "unchanged")
            elif response_id is None and not discard_on_stop:
                try:
                    if self._commit(turn) and on_saved_stop:
                        on_saved_stop(turn)
                except PoolError:
                    # Cancellation has no terminal event to carry the failed save.
                    if on_unsaved_stop:
                        on_unsaved_stop(turn.files or "unchanged")
            raise
        except (PoolError, TimeoutError) as exc:
            turn.status = "failed"
            if turn.rounds:
                turn.rounds[-1]["status"] = "timeout" if isinstance(exc, TimeoutError) else "failed"
                unstarted = [tool_event(round_number, t) for t in step.get("tools", ())
                             if "outcome" not in t or "error" in t]
            turn.error_code = ("timeout" if isinstance(exc, TimeoutError)
                               else "context_limit_exceeded" if getattr(exc, "code", None) == "context_limit_exceeded"
                               else "model_error")
            message = "The reply took too long." if isinstance(exc, TimeoutError) else str(exc)
            terminal = {"type": "error", "message": message}
            if code := getattr(exc, "code", None):
                terminal["code"] = code
        finally:
            writer = chat_json = None
            self._reply_done.set()
            self._reply_done = None
            self.last_activity = monotonic()

        reasoning.finish(turn)
        try:
            if terminal.get("code") == "temporary_limit":
                terminal.update(unsaved=True, files=turn.files or "unchanged")
            elif response_id is None:
                self._commit(turn)
                terminal.update(turn.answer_notice())
            elif turn.status == "failed":
                self.finish_playback(response_id, interrupted=False)
                terminal["text"] = turn.assistant
            if turn.id is not None:
                terminal["turn_id"] = turn.id
                if turn.error_code:
                    terminal.update(code=turn.error_code, files=turn.files, turn_status=turn.status)
                elif not self.temporary and (files := turn.files):
                    terminal["files"] = files
        except PoolError as exc:
            terminal = {"type": "error", "message": str(exc), "code": getattr(exc, "code", "save_failed"),
                        "unsaved": True, "files": turn.files or "unchanged"}
            if response_id is not None:
                terminal.update(response_id=response_id, text=turn.assistant)
        for event in unstarted:
            yield event
        if trace and trace.pending:
            yield trace.event(step, turn.error_code)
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
