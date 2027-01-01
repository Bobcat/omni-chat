"""Authorize voice connections and run the voice WebSocket."""

import logging
from time import monotonic
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect

from app.api.access import (
    GUEST_COOKIE, file_restriction, has_operator_access, owned_chat, require_chat, require_same_origin,
    same_origin, set_guest_cookie,
)
from app.api.models import reply_controls
from app.api.replies import live_chat, reply_tools
from app.config import ChatSettings, LIMITS
from app.upstreams.asr.pool import ASRPoolError
from app.voice.session import VOICE_LANGUAGE_PATTERN, VoiceSession

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/api/conversations/{conversation_id}/voice/cookie", status_code=204)
async def voice_cookie(conversation_id: UUID, request: Request) -> Response:
    # WebSocket frames cannot set cookies. Only a spoken turn can extend the deadline.
    require_same_origin(request)
    owner, _ = require_chat(request, conversation_id)
    age = request.app.state.chat_store.remaining(owner)
    if age <= 0:
        raise HTTPException(404, "Chat not found.")
    response = Response(status_code=204)
    set_guest_cookie(response, request.cookies[GUEST_COOKIE], age)
    return response


@router.websocket("/api/conversations/{conversation_id}/voice")
async def voice_session(
    socket: WebSocket,
    conversation_id: UUID,
    language: str | None = Query(default=None, pattern=VOICE_LANGUAGE_PATTERN),
    thinking: Literal["enabled", "disabled"] | None = None,
    reasoning_effort: str | None = Query(default=None, min_length=1, max_length=LIMITS.reasoning_effort_chars),
) -> None:
    state = socket.app.state
    result = (owned_chat(socket, conversation_id)
              if same_origin(socket) and "x-temporary-key" not in socket.headers else None)
    if result is None:
        await socket.close(code=1008)
        return
    owner, chat = result
    operator = has_operator_access(socket)
    conversation = live_chat(state, owner, conversation_id, chat["model"])

    conversation.voice_connections += 1
    try:
        await socket.accept()
        try:
            controls = await reply_controls(
                state.llm_pool, conversation.model, thinking, reasoning_effort,
                include_remote=operator,
            )
        except HTTPException as exc:
            await socket.send_json({"type": "voice_error", "message": exc.detail})
            await socket.close(code=1008)
            return
        settings = state.voice_settings
        if not settings.runner.vad.enabled or not settings.runner.vad.venv:
            await socket.send_json({
                "type": "voice_error",
                "message": "Enable live.rolling.vad and set its venv path in config/local.json.",
            })
            await socket.close(code=1011)
            return

        def spoken_settings() -> ChatSettings:
            if operator and not has_operator_access(socket):
                raise RuntimeError("Browser pairing expired. Reload OmniChat.")
            current = state.chat_store.get_chat(owner, chat["id"])
            if current is None or not state.chat_store.renew(owner):
                raise RuntimeError("The voice chat has expired.")
            return current["settings"]

        session = VoiceSession(
            socket, conversation, state.asr_pool, state.llm_pool, settings, state.tts_pool,
            language=None if language == "auto" else language or settings.language,
            controls=controls, settings_for_reply=spoken_settings, public=not operator,
            file_restriction=file_restriction(socket),
            tools_for_reply=lambda: reply_tools(socket, owner, conversation, chat_id=chat["id"]),
        )
        await session.run()
    except WebSocketDisconnect:
        return
    except (ASRPoolError, ValueError, RuntimeError, OSError) as exc:
        logger.exception("Voice session failed")
        message = str(exc) if isinstance(exc, ASRPoolError) else "Voice session failed."
        try:
            await socket.send_json({"type": "voice_error", "message": message})
            await socket.close(code=1011)
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
    finally:
        conversation.voice_connections -= 1
        conversation.last_activity = monotonic()
