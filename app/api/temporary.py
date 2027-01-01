"""Check Temporary Chat credentials and handle in-memory replies and files."""

import asyncio
from contextlib import aclosing
import json
from time import monotonic
from urllib.parse import unquote_to_bytes
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field, ValidationError
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from app.agent.temporary import Session, SessionFull, TemporaryChats
from app.api.access import (
    files_enabled, guest_owner, is_direct_local_request, require_same_origin, set_guest_cookie,
    temporary_public_request,
)
from app.api.files import download_headers, receive_upload
from app.api.models import reply_controls
from app.api.replies import ChatMessage, MAX_MESSAGE_CHARS, ReplyResponse, reply_tools
from app.chats.files import TemporaryFiles
from app.config import LIMITS
from app.upstreams.sandbox.files import MAX_ENTRIES

router = APIRouter()


class TemporaryMessage(ChatMessage):
    model: str = Field(min_length=1, max_length=LIMITS.model_name_chars)
    request_id: UUID


class TemporaryDownload(StreamingResponse):
    def __init__(self, session: Session, data: bytes, filename: str):
        self.session = session

        async def chunks():
            for start in range(0, len(data), 65536):
                yield data[start:start + 65536]

        super().__init__(chunks(), media_type="application/octet-stream", headers=download_headers(filename, len(data)))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # A slow download must not pin old file versions across replacements.
        with self.session.operation():
            await super().__call__(scope, receive, send)


def temporary_registry(request: Request) -> TemporaryChats:
    require_same_origin(request)
    registry = getattr(request.app.state, "temporary", None)
    if registry is None or request.query_params or not (
        is_direct_local_request(request) or temporary_public_request(request)
    ):
        raise HTTPException(404, "Temporary Chat is unavailable.", headers={"Cache-Control": "no-store"})
    return registry


def temporary_session(request: Request) -> Session:
    registry = temporary_registry(request)
    keys = request.headers.getlist("x-temporary-key")
    owner = guest_owner(request)
    session = registry.find(owner, keys[0]) if owner and len(keys) == 1 else None
    if session is None or session.public != temporary_public_request(request):
        raise HTTPException(404, "Temporary Chat ended.", headers={"Cache-Control": "no-store"})
    return session


def temporary_files_enabled(request: Request) -> bool:
    return files_enabled(request) and request.app.state.temporary.options.bash_python


def temporary_files(request: Request, session: Session) -> TemporaryFiles:
    def owned() -> bool:
        return not session.closed and session.expires > monotonic() and guest_owner(request) == session.owner

    return TemporaryFiles(session.files, owned)


def temporary_transfer(request: Request) -> tuple[Session, TemporaryFiles, str]:
    session = temporary_session(request)
    if not temporary_files_enabled(request):
        raise HTTPException(403, "File access is unavailable.")
    if session.writing:
        raise HTTPException(423, "Wait for the current operation to finish.")
    try:
        encoded, = request.headers.getlist("x-file-path")
        path = unquote_to_bytes(encoded).decode()
    except ValueError:
        raise HTTPException(422, "Invalid file path.") from None
    return session, temporary_files(request, session), path


@router.put("/api/temporary/input")
async def temporary_upload(request: Request) -> Response:
    session, files, name = temporary_transfer(request)
    replace = request.headers.getlist("x-replace-file") == ["true"]
    try:
        with session.operation():
            async with asyncio.timeout(LIMITS.message_timeout_s):
                result = await receive_upload(request, files, name, replace)
                session.touch()
    except asyncio.CancelledError:
        if not session.closed:
            raise
        raise HTTPException(404, "Temporary Chat ended.") from None
    except TimeoutError:
        raise HTTPException(408, "Upload timed out.") from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/api/temporary/output")
async def temporary_download(request: Request) -> Response:
    session, files, path = temporary_transfer(request)
    try:
        data = files.output(path)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "File not found.") from None
    session.touch()
    return TemporaryDownload(session, data, path.rsplit("/", 1)[-1])


@router.post("/api/temporary/start")
async def start_temporary(request: Request) -> Response:
    registry = temporary_registry(request)
    public = temporary_public_request(request)
    if public and request.headers.getlist("x-temporary-disclosure") != ["accepted"]:
        raise HTTPException(403, "Confirm the notice before starting Temporary Chat.")
    owner = guest_owner(request)
    token = None
    if "x-temporary-key" in request.headers or len(request.headers.getlist("x-replace-session")) > 1:
        raise HTTPException(422, "Start a new temporary chat without a session key.")
    if not owner:
        if "x-replace-session" in request.headers:
            raise HTTPException(404, "Temporary Chat ended.")
        if error := registry.capacity_error(public):
            raise HTTPException(409, error)
        owner, token = request.app.state.chat_store.create_guest()
    result = registry.start(owner, request.headers.get("x-replace-session"), public=public)
    if "key" in result and temporary_files_enabled(request):
        result["files"] = True
    response = JSONResponse(result, status_code=201 if "key" in result else 409, headers={"Cache-Control": "no-store"})
    if token:
        set_guest_cookie(response, token)
    return response


@router.post("/api/temporary/end")
async def end_temporary(request: Request) -> Response:
    temporary_session(request)
    request.app.state.temporary.end(request.headers["x-temporary-key"])
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/api/temporary/status")
async def temporary_status(request: Request) -> Response:
    session = temporary_session(request)
    request_id = request.headers.get("x-reply-id")
    result = {"idle_s": max(0, session.expires - monotonic()), "busy": session.writing}
    if request_id and session.writing:
        result["state"] = "running"
    if request_id and not session.writing:
        try:
            request_id = str(UUID(request_id))
        except ValueError:
            raise HTTPException(422, "Invalid reply ID.") from None
        result.update(session.outcome(request_id))
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/api/temporary/messages")
async def temporary_message(request: Request) -> Response:
    session = temporary_session(request)
    state = request.app.state
    options = state.temporary.options
    if session.writing:
        raise HTTPException(409, "Wait for the current operation to finish.")
    files = temporary_files(request, session) if temporary_files_enabled(request) else None
    max_body = MAX_MESSAGE_CHARS * 12 + LIMITS.message_envelope_bytes
    if files:
        # A filename can contain 255 ASCII bytes, each escaped as six JSON bytes.
        max_body += MAX_ENTRIES * (255 * 6 + 3)
    payload = bytearray()
    try:
        with session.operation():
            async with asyncio.timeout(LIMITS.message_timeout_s):
                async for chunk in request.stream():
                    # JSON can encode one Unicode character as two escaped surrogates.
                    if len(payload) + len(chunk) > max_body:
                        raise HTTPException(413, "Message too large.")
                    payload.extend(chunk)
    except asyncio.CancelledError:
        if not session.closed:
            raise
        raise HTTPException(404, "Temporary Chat ended.") from None
    except TimeoutError:
        raise HTTPException(408, "Message timed out.") from None
    except ClientDisconnect:
        raise HTTPException(499, "Message disconnected.") from None
    try:
        message = TemporaryMessage.model_validate_json(payload)
    except ValidationError:
        raise HTTPException(422, "Invalid temporary message.") from None
    text = message.text.strip()
    if not text or len(message.text) > MAX_MESSAGE_CHARS:
        raise HTTPException(422, f"Enter a text message of up to {MAX_MESSAGE_CHARS:,} characters.")
    if (state.llm_pool.is_remote_chat_model(message.model)
            or (options.verified_models is not None and message.model not in options.verified_models)):
        raise HTTPException(403, "Temporary Chat requires a verified local model.")
    request_id = str(message.request_id)
    if message.uploads and files is None:
        raise HTTPException(422, "Uploads are unavailable.")
    try:
        uploads = files.uploaded_names(message.uploads) if files else []
    except ValueError:
        raise HTTPException(422, "An uploaded file is unavailable.") from None

    async def lines():
        try:
            temporary_session(request)
            if session.writing or request_id in session.turns:
                raise HTTPException(409, "This reply is active or already complete.")
            with session.operation():
                controls = await reply_controls(
                    state.llm_pool, message.model, message.thinking, message.reasoning_effort, include_remote=False,
                )
                if controls.get("allow_remote"):
                    raise HTTPException(403, "Temporary Chat requires a local model.")
                temporary_session(request)
                async with aclosing(session.reply(
                    state.llm_pool, model=message.model, text=text, request_id=request_id, controls=controls,
                    handlers=reply_tools(request, session.owner, session.chat, temporary=options,
                                         files=files or temporary_files(request, session), model=message.model),
                    uploads=uploads,
                )) as events:
                    async for event in events:
                        yield json.dumps(event, ensure_ascii=False) + "\n"
        except asyncio.CancelledError:
            if not session.closed:
                raise
            yield json.dumps({"type": "error", "code": "session_ended", "message": "Temporary Chat ended."}) + "\n"
        except (HTTPException, SessionFull) as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            code = "session_ended" if session.closed else getattr(exc, "code", None)
            yield json.dumps({"type": "error", "message": detail, "code": code}) + "\n"

    return ReplyResponse(lines(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store, no-transform"})
