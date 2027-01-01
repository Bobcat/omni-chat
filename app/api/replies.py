"""Start, stream and recover replies in saved chats."""

import asyncio
from contextlib import aclosing
import json
import logging
import sqlite3
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, HTTPConnection
from starlette.types import Receive, Scope, Send

from app.agent.prompts.reply import TITLE_INSTRUCTIONS
from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.agent.tools.contract import ReplyTool
from app.agent.tools.history import History
from app.api.access import (
    files_enabled, has_operator_access, is_direct_local_request, renew_guest, require_chat,
    require_same_origin,
)
from app.api.models import reply_controls
from app.chats.files import ChatFiles, TemporaryFiles
from app.chats.store import ChatLimit
from app.chats.turns import ChatTurn
from app.config import LIMITS, TemporaryChatOptions
from app.upstreams.llm.client import PoolError
from app.upstreams.sandbox.files import MAX_ENTRIES

router = APIRouter()
logger = logging.getLogger(__name__)
MAX_MESSAGE_CHARS = LIMITS.message_chars
INSTANCE_ID = uuid4().hex


class ChatMessage(BaseModel, extra="forbid"):
    text: str
    request_id: UUID | None = None
    thinking: Literal["enabled", "disabled"] | None = None
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=LIMITS.reasoning_effort_chars)
    uploads: list[str] = Field(default_factory=list, max_length=MAX_ENTRIES)


class ReplyResponse(StreamingResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # A reply can be idle while waiting for a tool. Always listen for Stop
        # rather than waiting for the next send to detect a disconnected client.
        async with aclosing(self.body_iterator):
            stream = asyncio.create_task(self.stream_response(send))
            disconnect = asyncio.create_task(self.listen_for_disconnect(receive))
            try:
                done, _ = await asyncio.wait((stream, disconnect), return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            except OSError as exc:
                raise ClientDisconnect() from exc
            finally:
                stream.cancel()
                disconnect.cancel()
                await asyncio.gather(stream, disconnect, return_exceptions=True)
        if self.background is not None:
            await self.background()


def reply_tools(
    connection: HTTPConnection, owner: str, conversation: Conversation, *, chat_id: str | None = None,
    temporary: TemporaryChatOptions | None = None, files: ChatFiles | TemporaryFiles | None = None,
    model: str | None = None,
) -> list[ReplyTool]:
    state = connection.app.state
    enabled = files_enabled(connection) and (temporary is None or temporary.bash_python)
    runner = state.sandbox_pool if enabled else None
    public = not is_direct_local_request(connection)
    if runner and chat_id and temporary is None:
        files = state.chat_store.files_for(owner, chat_id, public=public)
    fetch, view = getattr(state, "web_fetch", None), getattr(state, "view_image", False)
    if (fetch or view) and (not has_operator_access(connection)
                            or state.llm_pool.is_remote_chat_model(model or conversation.model)):
        fetch, view = None, False
    history = None
    if chat_id:
        history = History(tuple(conversation.turns), lambda: state.chat_store.owns_chat(owner, chat_id))
    elif temporary and files:
        history = History(tuple(conversation.turns), files.owned)
    return select_reply_tools(
        state.web_search, owner=owner, first_source=conversation.next_source,
        runner=runner, files=files if enabled else None, public=public,
        fetch=fetch, view_image=view, history=history,
    )


def live_chat(state, owner: str, conversation_id: UUID, model: str) -> Conversation:
    conversation = state.conversations.get(conversation_id)
    if conversation is not None:
        return conversation

    async def suggest_title(turn: ChatTurn) -> None:
        try:
            async with asyncio.timeout(3):
                pool = state.llm_pool
                if await pool.loaded_local_model():
                    text = json.dumps({"user": turn.user[:512], "assistant": turn.assistant[:512]}, ensure_ascii=False)
                    title = (await pool.local_output(TITLE_INSTRUCTIONS, text, 48)).strip()
                    if title.isprintable() and 0 < len(title) <= LIMITS.chat_title_chars:
                        state.chat_store.finish_title(str(conversation_id), turn.id, title)
        except (PoolError, TimeoutError, sqlite3.Error):
            pass
        finally:
            if conversation.title_task is asyncio.current_task():
                conversation.title_task = None

    def save_turn(turn: ChatTurn) -> None:
        try:
            if state.chat_store.save_turn(owner, str(conversation_id), turn):
                conversation.title_task = asyncio.create_task(suggest_title(turn))
        except (sqlite3.Error, ChatLimit) as exc:
            if turn.request_id:
                try:
                    state.chat_store.end_attempt(str(conversation_id), turn.request_id, "unsaved",
                                                 turn.files or "unchanged")
                except sqlite3.Error:
                    logger.exception("Could not record an unsaved reply")
            if isinstance(exc, ChatLimit):
                raise PoolError(str(exc)) from exc
            logger.exception("Could not save an OmniChat turn")
            raise PoolError("The reply could not be saved.") from exc

    conversation = Conversation(state.chat_store.turns(owner, str(conversation_id)),
                                model=model, save_turn=save_turn)
    state.conversations[conversation_id] = conversation
    return conversation


@router.post("/api/conversations/{conversation_id}/replies/{request_id}/status")
async def reply_status(conversation_id: UUID, request_id: UUID, request: Request, response: Response) -> dict:
    require_same_origin(request)
    owner, chat = require_chat(request, conversation_id)
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    # A missing ID on a different server instance cannot prove that nothing ran.
    seal = "unstarted" if request.headers.get("x-chat-instance") == INSTANCE_ID else "unconfirmed"
    public = not is_direct_local_request(request)
    try:
        outcome = state.chat_store.attempt(owner, chat["id"], str(request_id), public=public, seal=seal)
        conversation = state.conversations.get(conversation_id)
        if outcome["state"] == "running" and conversation is not None:
            try:
                await asyncio.wait_for(conversation.wait_for_reply(), timeout=LIMITS.reply_settle_s)
            except TimeoutError:
                return outcome
            require_chat(request, conversation_id)
            outcome = state.chat_store.attempt(owner, chat["id"], str(request_id), public=public, seal=seal)
        # No worker remains. Even the attempt update can fail on a full disk.
        if outcome["state"] == "running":
            return {"state": "unconfirmed", "turns": []}
        return outcome
    except (ChatLimit, sqlite3.Error):
        return {"state": "unconfirmed", "turns": []}


@router.post("/api/conversations/{conversation_id}/messages")
async def send_message(
    conversation_id: UUID, message: ChatMessage, request: Request
) -> StreamingResponse:
    require_same_origin(request)
    owner, chat = require_chat(request, conversation_id)
    if len(message.text) > MAX_MESSAGE_CHARS:
        raise HTTPException(422, f"Messages can contain up to {MAX_MESSAGE_CHARS:,} characters.")
    text = message.text.strip()
    if not text:
        raise HTTPException(422, "Enter a message.")
    state = request.app.state
    chat_id = str(conversation_id)
    uploads = []
    if message.uploads:
        if not files_enabled(request):
            raise HTTPException(403, "Uploads are unavailable.")
        files = state.chat_store.files_for(owner, chat_id)
        try:
            async with files.lock:
                uploads = await run_in_threadpool(files.uploaded_names, message.uploads)
        except (ValueError, OSError):
            raise HTTPException(422, "An uploaded file is unavailable.") from None
    conversation = live_chat(state, owner, conversation_id, chat["model"])
    conversation.last_activity = monotonic()
    request_id = str(message.request_id) if message.request_id is not None else None
    operator = has_operator_access(request)
    model = conversation.model
    controls = await reply_controls(
        request.app.state.llm_pool, model, message.thinking, message.reasoning_effort, include_remote=operator,
    )

    async def lines():
        if not state.chat_store.owns_chat(owner, chat_id):
            yield json.dumps({"type": "error", "message": "The chat changed. Reopen it and try again."}) + "\n"
            return
        if conversation.model != model:
            yield json.dumps({"type": "error", "message": "The selected model changed. Send the message again."}) + "\n"
            return
        if operator and not has_operator_access(request):
            yield json.dumps({"type": "error", "message": "Browser pairing expired. Reload OmniChat."}) + "\n"
            return
        public = not is_direct_local_request(request)
        if request_id:
            try:
                claim = state.chat_store.attempt(owner, chat_id, request_id, public=public)
            except ChatLimit as exc:
                yield json.dumps({"type": "error", "message": str(exc)}) + "\n"
                return
            except sqlite3.Error:
                yield json.dumps({"type": "error", "message": "The reply could not be started."}) + "\n"
                return
            if claim["state"] != "claimed":
                yield json.dumps({"type": "error", "message": "This reply is active or already complete."}) + "\n"
                return
        remaining = "unconfirmed"
        publication = None

        def unsaved_stop(files: str) -> None:
            nonlocal remaining, publication
            remaining, publication = "unsaved", files

        try:
            async with aclosing(conversation.reply(
                state.llm_pool, text, handlers=reply_tools(request, owner, conversation, chat_id=chat["id"]),
                request_id=request_id, uploads=uploads, public=public, on_unsaved_stop=unsaved_stop,
                controls=controls, settings=chat["settings"],
                trace_pool="dev" in request.query_params,
            )) as events:
                async for event in events:
                    if event.get("turn_id") is not None or event.get("unsaved"):
                        remaining = None  # The save already consumed or settled the claim.
                    yield json.dumps(event, ensure_ascii=False) + "\n"
        except (asyncio.CancelledError, GeneratorExit):
            if remaining == "unconfirmed":
                remaining = "stopped"
            raise
        finally:
            if request_id and remaining:
                try:
                    state.chat_store.end_attempt(chat_id, request_id, remaining, publication)
                except sqlite3.Error:
                    logger.exception("Could not close the reply attempt")

    response = ReplyResponse(
        lines(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store, no-transform"},
    )
    renew_guest(request, response, owner)
    return response
