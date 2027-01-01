"""Manage saved chats, their settings and individual turns."""

import asyncio
from contextlib import asynccontextmanager
import sqlite3
from time import monotonic
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.agent.tool_loop import Conversation, default_chat_settings
from app.api.access import (
    guest_owner, has_operator_access, require_chat, require_same_origin, set_guest_cookie,
)
from app.api.models import loaded_chat_models, preferred_model, require_loaded_model
from app.api.replies import live_chat
from app.config import ChatSettings, LIMITS

router = APIRouter()
CONVERSATION_IDLE_S = LIMITS.conversation_idle_s


class ChatChoice(BaseModel, extra="forbid"):
    model: str | None = Field(default=None, max_length=LIMITS.model_name_chars)
    settings: ChatSettings = Field(default_factory=default_chat_settings)


class ChatTitle(BaseModel, extra="forbid", str_strip_whitespace=True):
    title: str = Field(min_length=1, max_length=LIMITS.chat_title_chars, pattern=r"^[^\x00-\x1f\x7f]+$")


@router.get("/api/conversations")
async def list_conversations(request: Request, response: Response) -> list[dict]:
    response.headers["Cache-Control"] = "no-store"
    owner = guest_owner(request)
    if not owner:
        return []
    state = request.app.state
    chats = state.chat_store.list_chats(owner)
    pending = [chat.title_task for row in chats
               if (chat := state.conversations.get(UUID(row["id"]))) and chat.title_task]
    if pending:
        await asyncio.wait(pending)
        return state.chat_store.list_chats(owner) if guest_owner(request) == owner else []
    return chats


@router.post("/api/conversations", status_code=201)
async def create_conversation(request: Request, response: Response, choice: ChatChoice | None = None) -> dict:
    require_same_origin(request)
    state = request.app.state
    choice = choice or ChatChoice()
    if choice.model is not None:
        await require_loaded_model(state.llm_pool, choice.model, include_remote=has_operator_access(request))
        model = choice.model
    else:
        loaded = await loaded_chat_models(state.llm_pool, include_remote=has_operator_access(request))
        model = preferred_model(state.new_chat_models, loaded)
        if model is None:
            raise HTTPException(409, "No preferred model is loaded. Select a loaded model.")
    cutoff = monotonic() - CONVERSATION_IDLE_S
    for conversation_id, conversation in list(state.conversations.items()):
        if conversation.idle_before(cutoff):
            del state.conversations[conversation_id]
    conversation_id = uuid4()
    owner, token = state.chat_store.create_chat(guest_owner(request), str(conversation_id), model,
                                                **choice.settings.model_dump())
    if token is not None:
        set_guest_cookie(response, token)
    response.headers["Cache-Control"] = "no-store"
    live_chat(state, owner, conversation_id, model)
    return {"id": conversation_id, "model": model, "settings": choice.settings}


@router.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: UUID, request: Request, response: Response) -> dict:
    owner, chat = require_chat(request, conversation_id)
    state = request.app.state
    chat_id = str(conversation_id)
    response.headers["Cache-Control"] = "no-store"
    return {
        **chat,
        "turns": [turn.for_browser() for turn in state.chat_store.turns(owner, chat_id)],
    }


@router.put("/api/conversations/{conversation_id}/title", status_code=204)
async def rename_chat(conversation_id: UUID, change: ChatTitle, request: Request) -> None:
    require_same_origin(request)
    owner, chat = require_chat(request, conversation_id)
    if not request.app.state.chat_store.set_title(owner, chat["id"], change.title):
        raise HTTPException(404, "Chat not found.")


@router.get("/api/conversations/{conversation_id}/settings")
async def get_chat_settings(conversation_id: UUID, request: Request, response: Response) -> ChatSettings:
    _, chat = require_chat(request, conversation_id)
    response.headers["Cache-Control"] = "no-store"
    return chat["settings"]


@router.put("/api/conversations/{conversation_id}/settings", status_code=204)
async def set_chat_settings(conversation_id: UUID, settings: ChatSettings, request: Request) -> None:
    require_same_origin(request)
    owner, _ = require_chat(request, conversation_id)
    if not request.app.state.chat_store.set_settings(owner, str(conversation_id), settings):
        raise HTTPException(404, "Chat not found.")


@router.get("/api/conversations/{conversation_id}/turns/{turn_id}")
def get_turn(conversation_id: UUID, turn_id: int, request: Request) -> Response:
    owner, chat = require_chat(request, conversation_id)
    turn = request.app.state.chat_store.turn(owner, chat["id"], turn_id)
    if turn is None:
        raise HTTPException(404, "Chat not found.")
    return Response(turn.to_json(pretty=True), media_type="application/json",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@asynccontextmanager
async def idle_chat_for_deletion(request: Request, conversation_id: UUID):
    require_same_origin(request)
    owner, chat = require_chat(request, conversation_id)
    state = request.app.state

    def idle_chat() -> Conversation | None:
        conversation = state.conversations.get(conversation_id)
        if conversation is not None and conversation.active:
            raise HTTPException(409, "Stop the active reply or voice session before deleting.")
        return conversation

    idle_chat()
    async with state.chat_store.file_lock(chat["id"]):
        yield owner, chat["id"], idle_chat()


@router.delete("/api/conversations/{conversation_id}/turns/{turn_id}")
async def delete_last_turn(conversation_id: UUID, turn_id: int, request: Request, response: Response) -> dict:
    async with idle_chat_for_deletion(request, conversation_id) as (owner, chat_id, conversation):
        try:
            turn = request.app.state.chat_store.delete_last_turn(owner, chat_id, turn_id)
        except sqlite3.IntegrityError:
            raise HTTPException(404, "Chat not found.") from None
        if turn is None:
            raise HTTPException(409, "The chat changed or a reply is in progress. Check the last turn.")
        if conversation is not None:
            conversation.turns[:] = [t for t in conversation.turns if t.id != turn_id]
    response.headers["Cache-Control"] = "no-store"
    return {"user": turn.user, "uploads": turn.uploads}


@router.delete("/api/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: UUID, request: Request) -> Response:
    state = request.app.state
    async with idle_chat_for_deletion(request, conversation_id) as (owner, chat_id, _):
        try:
            if not state.chat_store.delete_chat(owner, chat_id):
                raise HTTPException(404, "Chat not found.")
        except OSError:
            state.conversations.pop(conversation_id, None)
            raise HTTPException(503, "Chat deleted. File cleanup will resume on restart.") from None
        state.conversations.pop(conversation_id, None)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
