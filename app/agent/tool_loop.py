"""Run model rounds and tools for text and voice replies."""

import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing
import json
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from app.agent.history.compaction import compact
from app.agent.history.render import history_notice, model_history, selected_history
from app.agent.history.selection import select_history
from app.agent.history.tokens import encoded, message_tokens, tokens
from app.agent.prompts import history as history_prompts
from app.agent.prompts import reply as reply_prompts
from app.agent.tool_batch import check_call_ids, prepare_batch, record_calls, run_batch
from app.agent.tools.contract import ReplyTool
from app.chats.turns import ChatJSON, ChatTurn, TurnReasoning, tool_event
from app.config import LIMITS, SANDBOX_CHAT_JSON, TOOL_HISTORY_MODE, ChatSettings
from app.upstreams.llm.client import ContextLimitExceeded, LLMPool, PoolError, output_budget
from app.upstreams.llm.trace import PoolTrace
from app.upstreams.sandbox.client import MAX_CHAT_BYTES


def reply_instructions(*, spoken: bool, interrupted: bool, handlers: dict[str, ReplyTool]) -> str:
    file_access = any(handler.file_access for handler in handlers.values())
    return (
        reply_prompts.ASSISTANT_INSTRUCTIONS
        + (reply_prompts.WEB_SOURCE_INSTRUCTIONS if "web_fetch" in handlers else
           reply_prompts.WEB_SEARCH_INSTRUCTIONS if "web_search" in handlers else "")
        + (reply_prompts.CHAT_FILE_INSTRUCTIONS if file_access else "")
        + (history_prompts.INTERRUPTION_INSTRUCTIONS if interrupted else "")
        + (reply_prompts.VOICE_INSTRUCTIONS if spoken else "")
    )


def _with_status(message: dict, **fields) -> dict:
    # Live instructions must stay out of saved results and future Full history.
    content = json.dumps({**json.loads(message["content"]), **fields}, ensure_ascii=False)
    return {**message, "content": content}


def default_chat_settings() -> ChatSettings:
    return ChatSettings(tool_history_mode=TOOL_HISTORY_MODE, transcript_access=True)


class _ReplyContext:
    """Reuse the history prefix and refresh the chat.json snapshot each eligible round."""

    def __init__(self, chat, turn: ChatTurn, options: dict, blocked: str | None):
        self.chat, self.turn = chat, turn
        self.options = options
        self.replay = options.pop("tool_loop_reasoning", "always")
        self.image_tokens = options.pop("tool_image_tokens", 0)
        self.viewer = None
        window = options.get("context_limit_tokens")
        self.reserve = output_budget(options.get("max_output_tokens", 4096), turn.thinking, window)
        if not window or window <= self.reserve + self.image_tokens:
            self.image_tokens = 0
        if turn.mode == "auto":
            turn.context_window = window
        context = reply_prompts.TURN_CLOCK_TEMPLATE.format(clock=turn.created_at)
        if turn.uploads:
            context += reply_prompts.UPLOAD_NOTICE + "".join(f"\n- /input/{name}" for name in turn.uploads)
        self.active = [{"role": "system", "content": context}, turn.messages[0]]
        self.blocked = blocked
        self.omitted = turn.mode not in ("auto", "full") and any(
            t.status != "failed" and any(m["role"] == "tool" for m in t.messages) for t in self.chat.turns
        )
        self.linked = False
        self.writer = self.chat_json = None
        self.selection = self.projection = None
        self.reasoning = TurnReasoning()

    def set_instructions(self, handlers, spoken):
        # The base instructions, tool definitions and Auto budgets last for the whole reply.
        if not self.image_tokens or self.options.get("allow_remote"):
            handlers.pop("view_image", None)
        self.viewer = handlers.get("view_image")
        interrupted = any(turn.status == "interrupted" for turn in self.chat.turns)
        self.base = reply_instructions(spoken=spoken, interrupted=interrupted, handlers=handlers)
        self.options["tools"] = [handler.definition for handler in handlers.values()]
        if self.turn.mode == "auto":
            self.header = tokens(self.base + self.active[0]["content"]) + encoded(self.options["tools"])

    async def prepare(self, pool, handlers, unavailable, tools_closed):
        turn = self.turn
        step = {"number": len(turn.rounds) + 1, "status": "running"}
        if self.viewer and self.viewer.image:
            step["image"] = {"call_id": self.viewer.image[0], "token_bound": self.image_tokens}
        if tools_closed and self.replay == "except_when_closed":
            for message in self.active:
                message.pop("reasoning_content", None)
            self.replay = "never"
        eligible = not tools_closed and any(
            handler.file_access and name not in unavailable for name, handler in handlers.items()
        )
        can_read = eligible and not self.blocked
        if turn.mode == "auto":
            header = self.header + (self.image_tokens if "image" in step else 0)
            if not turn.rounds:
                plan = await asyncio.to_thread(
                    compact, self.chat.turns, turn, self.active[1:], header, self.reserve, can_read,
                )
                self.selection = await select_history(pool, self.chat.turns, plan, self.chat.temporary)
                if plan.selection_error:
                    step["selection_error"] = plan.selection_error
                turn.placeholder_from, turn.full_from = plan.bounds
                if plan.rooms:
                    turn.selection = self.selection
            elif self.history and "image" in step and step["image"] != turn.rounds[-1].get("image"):
                # Only a new attachment can change the image cost of this prefix.
                estimate = await asyncio.to_thread(message_tokens, self.history + self.active[1:])
                cost = header + (tokens(history_prompts.CHAT_JSON_INSTRUCTIONS) if self.linked else 0)
                if cost + estimate > turn.context_window - self.reserve:
                    await self.compact_again(cost)
            self.omitted = bool(turn.full_from)

        # Refresh the snapshot and retry eligibility for this round, even if the history prefix is unchanged.
        self.chat_json = None
        if self.blocked:
            transcript = {"state": self.blocked}
        elif not self.omitted:
            transcript = {"state": "nothing_omitted"}
        elif not eligible:
            transcript = {"state": "no_eligible_tools"}
        else:
            if self.writer is None:
                self.writer = await asyncio.to_thread(ChatJSON, self.chat.turns, limit=MAX_CHAT_BYTES)
            self.reasoning.finish(turn)
            self.chat_json = self.writer.render(turn)
            self.linked = self.chat_json is not None
            transcript = {"state": "available", "bytes": len(self.chat_json)} if self.linked else {"state": "too_large"}
        self.retry_linked = self.linked or (can_read and not self.omitted)

        # Keep the last projection when file tools close. No new snapshot is needed.
        key = (turn.full_from, self.linked, turn.placeholder_from)
        if key != self.projection:
            kept = selected_history(self.chat.turns, self.selection, self.linked)
            self.history = kept + model_history(self.chat.turns, turn.mode, *key)
            self.kept = len(kept)
            self.projection = key
        if turn.mode == "auto":
            if self.replay == "never" and self.reasoning.total:
                step["prior_reasoning_omitted"] = True
            step["header_tokens"] = header + (tokens(history_prompts.CHAT_JSON_INSTRUCTIONS) if self.linked else 0)
        if not self.chat.temporary:
            step["transcript"] = transcript
        turn.rounds.append(step)
        return step

    async def compact_again(self, header):
        turn = self.turn
        plan = await asyncio.to_thread(
            compact, self.chat.turns, turn, self.active[1:], header, self.reserve, self.retry_linked, retry=True,
        )
        if plan.bounds == (turn.placeholder_from, turn.full_from):
            return False
        if plan.bounds[0] != turn.placeholder_from:
            self.selection = turn.selection = None
        turn.placeholder_from, turn.full_from = plan.bounds
        return True

    def visible_users(self):
        # Match original questions only, after any context-limit retry.
        yield len(self.chat.turns) + 1, self.turn.user
        selected = set(self.selection["positions"]) if self.selection else set()
        for i in reversed(range(len(self.chat.turns))):
            turn = self.chat.turns[i]
            if turn.status != "failed" and (i >= self.turn.placeholder_from or i in selected):
                yield i + 1, turn.user

    def messages(self, tools_closed, final_retry):
        messages = self.history + self.active
        if tools_closed:
            notice = reply_prompts.FINAL_RETRY if final_retry else reply_prompts.TOOLS_CLOSED
            if messages[-1]["role"] == "tool":
                messages[-1] = _with_status(messages[-1], tool_status=notice)
            elif self.turn.continued_after_limit:
                messages[-1] = {"role": "user", "content": f"{reply_prompts.OUTPUT_CUT_OFF} {notice}"}
        if self.turn.placeholder_from:
            first = 0 if self.history else 1  # The active question follows the clock.
            messages[first] = {**messages[first], "content": history_notice(self.linked) + messages[first]["content"]}
            if self.kept:
                resume = self.kept if self.kept < len(self.history) else len(self.history) + 1
                messages[resume] = {**messages[resume], "content": history_prompts.HISTORY_END + messages[resume]["content"]}
        return messages

    def continue_reply(self, output, bash):
        # The retry is a live instruction. Never invent a call or a tool result in history.
        message = {"role": "assistant", "content": output.text or ""}
        if output.reasoning and self.replay != "never":
            message["reasoning_content"] = output.reasoning
        if message["content"] or "reasoning_content" in message:
            self.active.append(message)
        hint = reply_prompts.OUTPUT_CUT_OFF + reply_prompts.CONTINUE_REPLY
        if bash and bash.file_access:
            hint += reply_prompts.SPLIT_COMMAND
        self.active.append({"role": "user", "content": hint})

    def drop_retry_reasoning(self):
        # Only recovery plans can carry reasoning without an executed call.
        dropped = False
        for i in reversed(range(len(self.active))):
            message = self.active[i]
            if not message.get("tool_calls") and message.pop("reasoning_content", None):
                dropped = True
                if not message["content"]:
                    self.active.pop(i)
        return dropped

    def add_results(self, step, reasoning, batch):
        assistant, *results = self.turn.messages[step["assistant_message"]:]
        if reasoning is not None and self.replay != "never":
            assistant = {**assistant, "reasoning_content": reasoning}
        self.active.append(assistant)
        for message, (_, handler, _, _) in zip(results, batch.items, strict=True):
            self.active.append(_with_status(message, **handler.budget_status()) if handler else message)


@dataclass
class _ModelOutput:
    text: str | None = None
    reasoning: str | None = None
    calls: list[dict] = field(default_factory=list)

    @property
    def has_text(self) -> bool:
        return bool(self.text and self.text.strip())


async def _stream_round(pool, context: _ReplyContext, step, output: _ModelOutput, charge, *, tools_closed, final_retry):
    turn, reasoning = context.turn, context.reasoning
    if trace := context.options.get("trace"):
        trace.history = len(context.history)
    yield {"type": "model_round", "round": step["number"]}
    image = {}
    if "image" in step:
        try:
            context.viewer.files.require_owner()
        except PermissionError:
            raise PoolError("This chat is no longer available.") from None
        image["tool_image"] = context.viewer.image
    upstream = pool.stream_reply(
        context.messages(tools_closed, final_retry), model=context.chat.model or None,
        instructions=context.base + (history_prompts.CHAT_JSON_INSTRUCTIONS if context.linked else ""),
        tools_closed=tools_closed, round_details=step, **image, **context.options,
    )
    chunks = []
    try:
        async with aclosing(upstream) as events:
            async for chunk in events:
                if isinstance(chunk, dict):
                    if chunk["type"] == "model_reasoning":
                        output.reasoning = chunk["text"]
                        if "reasoning" not in step:
                            if charge:
                                charge(output.reasoning)
                            reasoning.add(step, output.reasoning)
                    elif chunk["type"] == "reasoning_delta":
                        if charge:
                            charge(chunk["text"])
                        reasoning.add(step, chunk["text"])
                        yield {**chunk, "round": step["number"]}
                    else:
                        yield chunk
                    continue
                if not isinstance(chunk, (str, list)):
                    raise PoolError("Unexpected model output.")
                if charge:
                    charge(chunk)
                if isinstance(chunk, list):
                    output.calls = chunk
                    break
                chunks.append(chunk)
                yield {"type": "delta", "text": chunk}
    finally:
        if chunks:
            output.text = "".join(chunks)
        if output.calls or output.has_text:
            step["assistant_message"] = len(turn.messages)
            turn.messages.append({"role": "assistant", "content": output.text or ""})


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
    title_task: asyncio.Task | None = field(default=None, init=False)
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

    def _commit(self, turn: ChatTurn) -> bool:
        if (turn.status == "interrupted" or turn.error_code in ("timeout", "model_error")
                or (turn.error_code == "context_limit_exceeded" and turn.continued_after_limit)):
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
        options: dict[str, Any] = dict(controls or {})
        turn = ChatTurn([user], self.model, uploads=list(uploads or ()), request_id=request_id, mode=mode,
                        public=public, thinking=options.get("reasoning_effort") or options.get("thinking"))
        if not self.temporary:
            turn.transcript_access = settings.transcript_access
        blocked = file_restriction if SANDBOX_CHAT_JSON else "server"
        if trace:
            options["trace"] = trace
        if not spoken:
            options["with_context_usage"] = True
        context = _ReplyContext(self, turn, options, blocked if settings.transcript_access else "off")

        unstarted = []
        if response_id is not None:
            self.playback = SpokenReply(response_id, turn)
        handlers = {handler.definition["function"]["name"]: handler for handler in handlers}
        batch = None
        try:
            tools_closed = retrying = final_retry = False
            seen_ids: set[str] = set()
            refusals = recoveries = 0
            context.set_instructions(handlers, spoken)

            for remaining in reversed(range(LIMITS.max_reply_rounds)):
                # A returning runner must wait for the next round's file snapshot.
                unavailable = {name: reason for name, handler in handlers.items()
                               if seen_ids and (reason := handler.unavailable_reason)}
                tools_closed |= bool(seen_ids) and len(unavailable) == len(handlers)
                # Reserve the last round for an answer even if a tool never spends its budget.
                if not remaining:
                    tools_closed = final_retry = True
                step = await context.prepare(pool, handlers, unavailable, tools_closed)
                output = _ModelOutput()
                stream = _stream_round(pool, context, step, output, charge,
                                       tools_closed=tools_closed, final_retry=final_retry)
                try:
                    async with aclosing(stream) as events:
                        async for event in events:
                            yield event
                except ContextLimitExceeded as exc:
                    if not remaining or retrying or output.text is not None or "reasoning" in step or exc.emitted:
                        raise
                    if not context.drop_retry_reasoning():
                        if mode != "auto" or not await context.compact_again(step["header_tokens"]):
                            raise
                        retrying = True
                    step["status"] = "context_limit_exceeded"
                    if trace and trace.pending:
                        yield trace.event(step, exc.code)
                    continue

                if step.get("finish_reason") == "length" and handlers and not tools_closed:
                    step["status"] = "completed"
                    if recoveries >= 2:
                        break
                    recoveries += 1
                    if trace and trace.pending:
                        yield trace.event(step)
                    if output.has_text:
                        yield {"type": "delta", "text": "\n\n"}
                    context.continue_reply(output, handlers.get("bash") if "bash" not in unavailable else None)
                    retrying = False
                    continue

                if not output.calls:
                    after_tool = not tools_closed and context.active[-1]["role"] == "tool"
                    if output.has_text or (after_tool and turn.assistant.strip()):
                        step["status"] = "completed"
                        break
                    if not tools_closed or final_retry:
                        raise PoolError("The model returned an empty reply.")
                    step["status"] = "failed"
                    if trace and trace.pending:
                        yield trace.event(step, "model_error")
                    final_retry = True
                    continue

                calls = record_calls(turn, output.calls)
                if trace and trace.pending:
                    yield trace.event(step)
                unknown = any(name not in handlers for _, name, _ in calls)
                if (unknown and not seen_ids) or final_retry:
                    raise PoolError("llm-pool requested an unavailable tool.")
                final_retry = tools_closed
                # Bound repeated requests for a spent budget while other tools are still open.
                refusals = refusals + 1 if all(name in unavailable for _, name, _ in calls) else 0
                tools_closed |= unknown or refusals >= 2
                check_call_ids(calls, seen_ids)
                if output.has_text:
                    yield {"type": "delta", "text": "\n\n"}

                batch = prepare_batch(calls, step["tools"], handlers, unavailable, refused=unknown or final_retry,
                                      users=context.visible_users)
                running = run_batch(batch, turn, context.chat_json, temporary=self.temporary, charge=charge)
                async with aclosing(running) as events:
                    async for event in events:
                        yield event
                step["status"] = "completed"
                context.add_results(step, output.reasoning, batch)
                retrying = False

            terminal = {"type": "done"}
        except (asyncio.CancelledError, GeneratorExit):
            context.reasoning.finish(turn)
            turn.status = "interrupted"
            if turn.rounds and turn.rounds[-1]["status"] == "running":
                turn.rounds[-1]["status"] = "interrupted"
            discard_on_stop = batch is not None and batch.discard_on_stop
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
                unstarted = [tool_event(step["number"], t) for t in step.get("tools", ())
                             if "outcome" not in t or "error" in t]
            turn.error_code = ("timeout" if isinstance(exc, TimeoutError)
                               else "context_limit_exceeded" if getattr(exc, "code", None) == "context_limit_exceeded"
                               else "model_error")
            message = "The reply took too long." if isinstance(exc, TimeoutError) else str(exc)
            if isinstance(exc, ContextLimitExceeded) and "image" in turn.rounds[-1]:
                message = "The image and conversation exceed the model’s context limit. Try a shorter chat."
            terminal = {"type": "error", "message": message}
            if code := getattr(exc, "code", None):
                terminal["code"] = code
        finally:
            context.writer = context.chat_json = None
            if context.viewer:
                context.viewer.image = None
            self._reply_done.set()
            self._reply_done = None
            self.last_activity = monotonic()

        context.reasoning.finish(turn)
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
