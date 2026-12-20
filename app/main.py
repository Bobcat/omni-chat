import asyncio
from collections.abc import Coroutine
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import asdict, replace
from hashlib import blake2s
from html import escape
from io import BytesIO
import logging
import json
import os
from pathlib import Path
import sqlite3
from time import monotonic
from typing import Any, BinaryIO, Literal, TypeVar
from urllib.parse import quote, unquote
from uuid import UUID, uuid4

import grpc
import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect, HTTPConnection
from starlette.types import Receive, Scope, Send

from app import prompts
from app.attachments import AttachmentError
from app.attachments.inspection import MAX_CSV_BYTES, InvalidCSV, csv_name, inspect_csv
from app.attachments.service import Attachments, CSVStorageFull, CSVWriteBusy
from app.attachments.storage import AttachmentStorage
from app.config import (
    LIMITS, LOOPBACK_PORT, TemporaryChatOptions, VoiceSettings, load_deepseek_key, load_public_origin, load_settings,
)
from app.conversation.controller import Conversation
from app.conversation.live_voice import VOICE_LANGUAGE_PATTERN, VoiceSession
from app.conversation.model import ChatTurn
from app.conversation.model_switch import ModelSwitch, ModelSwitchError, loadable_models
from app.conversation.store import GUEST_AGE_S, ChatStore
from app.conversation.temporary import Session, SessionFull, TemporaryChats
from app.conversation.tool_selection import select_reply_tools, select_text_tools
from app.conversation.transcription import Transcriptions
from app.tools.contract import Deferred, ToolError
from app.tools.web_search import WebSearch
from app.upstreams.asr.pool import ASRPool, ASRPoolError
from app.upstreams.asr.worker import ASRWorker
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.sandbox.client import MAX_AUDIO_BYTES, SandboxError, SandboxPool
from app.upstreams.tts.client import TTSPool

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
CHAT_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    # KaTeX uses style attributes for glyph positioning and spacing.
    "style-src-attr 'unsafe-inline'; img-src 'self'; font-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
CONVERSATION_IDLE_S = LIMITS.conversation_idle_s
MAX_MESSAGE_CHARS = LIMITS.message_chars
GUEST_COOKIE = "__Host-omnichat-guest"
T = TypeVar("T")
logger = logging.getLogger(__name__)
SANDBOX_BUSY_REASONS = {"queue_full", "queue_timeout", "expired", "restart"}


class MessageRequest(BaseModel, extra="forbid"):
    text: str
    request_id: UUID | None = None
    attachment_id: UUID | None = None
    file_ids: list[UUID] = Field(default_factory=list, max_length=1)
    thinking: Literal["enabled", "disabled"] | None = None
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=LIMITS.reasoning_effort_chars)


class TemporaryMessage(MessageRequest):
    model: str = Field(min_length=1, max_length=LIMITS.model_name_chars)
    request_id: UUID


class ModelChoice(BaseModel):
    model: str = Field(max_length=LIMITS.model_name_chars)


class ChatChoice(BaseModel, extra="forbid"):
    model: str | None = Field(default=None, max_length=LIMITS.model_name_chars)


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


class AttachmentDownload(StreamingResponse):
    def __init__(self, record: dict, file: BinaryIO):
        self.file = file
        name = quote(record["name"], safe="")
        super().__init__(iter(lambda: file.read(64 * 1024), b""), media_type="application/octet-stream", headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
            "Content-Length": str(record["size_bytes"]),
            "X-Content-Type-Options": "nosniff",
        })

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with self.file:
            await super().__call__(scope, receive, send)


async def expire_csv_periodically(state) -> None:
    while True:
        await asyncio.sleep(LIMITS.csv_sweep_s)
        busy = {str(chat_id) for chat_id, chat in state.conversations.items() if chat.active}
        if state.attachments.csv_write_chat is not None:
            busy.add(state.attachments.csv_write_chat)
        try:
            state.attachments.expire(busy)
        except sqlite3.Error:
            logger.exception("Could not expire CSV attachments")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.public_origin = load_public_origin()
    pool_url = os.environ.get("OMNICHAT_LLM_POOL_URL", "http://127.0.0.1:8011")
    model = os.environ.get(
        "OMNICHAT_MODEL", "gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve"
    )
    settings = load_settings()
    proxy_name = settings["public_proxy_name"]
    if proxy_name is not None and not isinstance(proxy_name, str):
        raise ValueError("public_proxy_name must be a string or null.")
    app.state.public_proxy_name = proxy_name.strip() if proxy_name else None
    temporary = TemporaryChatOptions.model_validate(settings["temporary_chat"])
    python_pilot = os.environ.get("OMNICHAT_RUN_PYTHON", "")
    asr_settings = settings["asr_pool"]
    tts_settings = settings["tts_pool"]
    headers = {"Authorization": f"Bearer {asr_settings['token']}"} if asr_settings["token"] else {}
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                base_url=pool_url, trust_env=False,
                timeout=httpx.Timeout(LIMITS.llm_timeout_s, connect=LIMITS.llm_connect_timeout_s),
            )
        )
        asr_client = await stack.enter_async_context(
            httpx.AsyncClient(base_url=asr_settings["base_url"], headers=headers, timeout=5.0)
        )
        app.state.llm_pool = LLMPool(
            client, model,
            remote_chat_models=settings["llm_pool"]["remote_chat_models"],
            thinking_by_default_models=settings["llm_pool"]["thinking_by_default_models"],
        )
        locked_model = settings["llm_pool"]["locked_model"]
        app.state.model_switch = ModelSwitch(app.state.llm_pool, locked_model) if locked_model else None
        app.state.asr_pool = ASRPool(asr_client, float(asr_settings["timeout_s"]))
        app.state.voice_settings = VoiceSettings(settings["live"])
        app.state.tts_pool = None
        if tts_settings["target"]:
            channel = await stack.enter_async_context(grpc.aio.insecure_channel(tts_settings["target"]))
            app.state.tts_pool = TTSPool(channel, tts_settings)
        app.state.web_search = None
        sandbox_pool = SandboxPool.configured()
        app.state.sandbox_pool = sandbox_pool if python_pilot == "1" else None
        app.state.bash_enabled = os.environ.get("OMNICHAT_RUN_BASH") == "1"
        app.state.csv_enabled = (os.environ.get("OMNICHAT_CSV_ATTACHMENTS") == "1"
                                 and app.state.sandbox_pool is not None)
        app.state.python_csv = os.environ.get("OMNICHAT_PYTHON_CSV") == "1"
        if search_key := load_deepseek_key(settings["web_search"]["env_file"]):
            search_client = await stack.enter_async_context(httpx.AsyncClient(
                base_url="https://api.deepseek.com", trust_env=False,
                headers={"Authorization": f"Bearer {search_key}"},
                timeout=LIMITS.search_timeout_s,
            ))
            app.state.web_search = WebSearch(search_client, market=settings["web_search"]["market"])
        app.state.conversations = {}
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        database = Path(os.environ.get("OMNICHAT_CHAT_DB") or data_home / "omni-chat/chats.sqlite3")
        database = database.expanduser().resolve()
        storage = stack.enter_context(AttachmentStorage(database).locked())
        app.state.chat_store = ChatStore(database)
        app.state.attachments = Attachments(app.state.chat_store, storage)
        app.state.attachments.sweep()
        app.state.attachments.expire(set())
        app.state.transcription = None
        # Upload inspection is isolated, but the worker still decodes the original file.
        if (not app.state.public_origin and python_pilot != "1"
                and (queue := os.environ.get("OMNICHAT_TRANSCRIPTION_QUEUE"))):
            app.state.transcription = Transcriptions(
                app.state.chat_store, ASRWorker(Path(queue).expanduser()), app.state.llm_pool,
                sandbox_pool=sandbox_pool,
            )
            task = asyncio.create_task(app.state.transcription.run())
        app.state.temporary = None
        background = [asyncio.create_task(expire_csv_periodically(app.state))]
        if temporary.enabled and client.base_url.host not in {"127.0.0.1", "::1"}:
            logger.error("Temporary Chat requires a loopback LLM Pool endpoint.")
        elif temporary.enabled:
            app.state.temporary = TemporaryChats(temporary, app.state.attachments)
            background.append(asyncio.create_task(app.state.temporary.run()))
        try:
            yield
        finally:
            if app.state.temporary is not None:
                app.state.temporary.close()
            for job in background:
                job.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            if app.state.transcription is not None:
                await app.state.transcription.close()
                await task


app = FastAPI(title="OmniChat", lifespan=lifespan)
app.state.transcription = None
app.mount("/assets/{revision}", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def home(request: Request) -> HTMLResponse:
    revision = blake2s(digest_size=8)
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file():
            stat = path.stat()
            revision.update(f"{path.relative_to(STATIC_DIR)}:{stat.st_mtime_ns}:{stat.st_size}\n".encode())
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    if getattr(request.app.state, "transcription", None) is not None and is_direct_local_request(request):
        html = html.replace('data-audio-upload="0"', 'data-audio-upload="1"')
    public_origin = getattr(request.app.state, "public_origin", None)
    proxy = None
    if public_origin and request.headers.getlist("host") == [public_origin.removeprefix("https://")]:
        html = html.replace('data-public-chat="0"', 'data-public-chat="1"')
        proxy = getattr(request.app.state, "public_proxy_name", None)
    return HTMLResponse(
        html.replace("{{MESSAGE_CHARS}}", str(MAX_MESSAGE_CHARS))
        .replace("/static/", f"/assets/{revision.hexdigest()}/")
        .replace("{{PUBLIC_PROXY}}", escape(proxy or "The services that handle this connection")),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": CHAT_CONTENT_SECURITY_POLICY,
        },
    )


def same_origin(connection: HTTPConnection) -> bool:
    origins = connection.headers.getlist("origin")
    hosts = connection.headers.getlist("host")
    if len(origins) != 1 or len(hosts) != 1:
        return False
    public_origin = getattr(connection.app.state, "public_origin", None)
    if public_origin and hosts[0] == public_origin.removeprefix("https://"):
        # The tunnel terminates TLS. Match the configured origin instead of
        # letting a request header decide what the public scheme or host is.
        return origins[0] == public_origin
    server = connection.scope.get("server")
    if not server:
        return False
    scheme = {"ws": "http", "wss": "https"}.get(connection.url.scheme, connection.url.scheme)
    port = server[1]
    suffix = "" if (scheme, port) in {("http", 80), ("https", 443)} else f":{port}"
    return (hosts[0] in {f"{host}{suffix}" for host in ("127.0.0.1", "localhost", "[::1]")}
            and origins[0] == f"{scheme}://{hosts[0]}")


def require_same_origin(request: Request) -> None:
    if not same_origin(request):
        raise HTTPException(403, "Request origin does not match OmniChat.")
    if "x-temporary-key" in request.headers and not request.url.path.startswith("/api/temporary/"):
        raise HTTPException(403, "Temporary credentials cannot be used for regular chats.")


def on_loopback_listener(request: HTTPConnection) -> bool:
    return (tuple(request.scope.get("server") or ()) == ("127.0.0.1", LOOPBACK_PORT)
            and request.client is not None and request.client.host == "127.0.0.1")


def is_direct_local_request(request: HTTPConnection) -> bool:
    scheme = "ws" if request.scope["type"] == "websocket" else "http"
    host = "127.0.0.1" if LOOPBACK_PORT == 80 else f"127.0.0.1:{LOOPBACK_PORT}"
    return (on_loopback_listener(request)
            and request.url.scheme == scheme and request.headers.getlist("host") == [host]
            and not any(key in {"forwarded", "via", "x-real-ip"} or key.startswith(("x-forwarded-", "cf-"))
                        for key in request.headers))


def guest_owner(connection: HTTPConnection) -> str | None:
    return connection.app.state.chat_store.owner(connection.cookies.get(GUEST_COOKIE))


def owned_chat(connection: HTTPConnection, conversation_id: UUID) -> tuple[str, dict] | None:
    owner = guest_owner(connection)
    if owner is not None:
        chat = connection.app.state.chat_store.get_chat(owner, str(conversation_id))
        if chat is not None:
            return owner, chat
    return None


def require_chat(request: Request, conversation_id: UUID) -> tuple[str, dict]:
    result = owned_chat(request, conversation_id)
    if result is None:
        raise HTTPException(404, "Chat not found.")
    return result


def live_chat(state, owner: str, conversation_id: UUID, model: str | None) -> Conversation:
    conversation = state.conversations.get(conversation_id)
    if conversation is not None:
        return conversation

    def save_turn(turn: ChatTurn) -> None:
        try:
            state.chat_store.save_turn(owner, str(conversation_id), turn)
        except sqlite3.Error as exc:
            logger.exception("Could not save an OmniChat turn")
            raise PoolError("The reply could not be saved.") from exc

    conversation = Conversation(model=model or state.llm_pool.model, save_turn=save_turn)
    conversation.restore(state.chat_store.turns(owner, str(conversation_id)))
    state.conversations[conversation_id] = conversation
    return conversation


async def loaded_chat_models(pool: LLMPool, *, include_remote: bool = False) -> dict[str, dict]:
    try:
        return await pool.loaded_chat_models(include_remote=include_remote)
    except PoolError as exc:
        raise HTTPException(503, str(exc)) from exc


async def require_loaded_model(pool: LLMPool, model: str, *, include_remote: bool = False) -> dict:
    controls = (await loaded_chat_models(pool, include_remote=include_remote)).get(model)
    if controls is None:
        raise HTTPException(409, "That model is not available for chat. Select a loaded model.")
    return controls


@app.get("/api/models")
async def list_models(request: Request, response: Response) -> dict:
    pool = request.app.state.llm_pool
    direct_local = is_direct_local_request(request)
    try:
        catalog = await pool.chat_models(include_remote=direct_local)
        models = LLMPool.loaded_controls(catalog)
    except (PoolError, KeyError, TypeError) as exc:
        raise HTTPException(503, "The model list is unavailable.") from exc
    response.headers["Cache-Control"] = "no-store"
    unloaded = [name for name, entry in catalog.items() if not entry["is_loaded"]]
    result = {"default_model": pool.model, "models": list(models), "model_controls": models,
              "unloaded_models": unloaded}
    switch = getattr(request.app.state, "model_switch", None)
    if switch is not None and direct_local:
        result.update(locked_model=switch.locked_model, loadable_models=loadable_models(catalog, switch.locked_model))
    display = {}
    for name in (*models, *unloaded):
        labels = catalog[name].get("display")
        if isinstance(labels, dict):
            display[name] = {key: labels[key] for key in ("display_name", "short_description")
                             if isinstance(labels.get(key), str) and labels[key]}
    result["model_display"] = display
    if csv_input_enabled(request):
        result["csv_attachments"] = True
    registry = getattr(request.app.state, "temporary", None)
    if registry is not None and (direct_local or temporary_public_request(request)):
        allowed = registry.options.verified_models
        result["temporary_chat"] = {
            "models": [name for name in models if not catalog[name].get("remote")
                       and not pool.is_remote_chat_model(name) and (allowed is None or name in allowed)],
            "csv_upload": temporary_csv_input(request),
            "idle_s": LIMITS.temporary_idle_s,
        }
    return result


@app.post("/api/models/load", status_code=204)
async def load_model(choice: ModelChoice, request: Request) -> Response:
    require_same_origin(request)
    switch = getattr(request.app.state, "model_switch", None)
    if switch is None or not is_direct_local_request(request):
        raise HTTPException(403, "Model loading is available only in the configured local OmniChat.")
    try:
        await switch.load(choice.model)
    except ModelSwitchError as exc:
        raise HTTPException(409, str(exc)) from exc
    except PoolError as exc:
        raise HTTPException(503, str(exc)) from exc
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


def csv_enabled(request: Request) -> bool:
    return getattr(request.app.state, "csv_enabled", False) and is_direct_local_request(request)


def csv_input_enabled(request: Request) -> bool:
    return getattr(request.app.state, "python_csv", False) and csv_enabled(request)


def temporary_csv_input(request: Request) -> bool:
    state = request.app.state
    options = state.temporary.options
    reader = options.python or (options.bash and state.bash_enabled)
    return options.csv_upload and reader and csv_input_enabled(request)


async def reply_controls(
    pool: LLMPool, model: str, thinking: str | None, reasoning_effort: str | None, *, include_remote: bool,
) -> dict[str, str | bool]:
    controls = await require_loaded_model(pool, model, include_remote=include_remote)
    options: dict[str, str | bool] = {"ordered_system_messages": controls["ordered_system_messages"]}
    if controls.get("remote"):
        options["allow_remote"] = True
    if reasoning_effort is not None:
        if thinking is not None or reasoning_effort not in controls["reasoning_efforts"]:
            raise HTTPException(422, "That reasoning effort is not available for the selected model.")
        options["reasoning_effort"] = reasoning_effort
    elif thinking is not None:
        if thinking not in controls["thinking_modes"]:
            raise HTTPException(422, "That thinking mode is not available for the selected model.")
        options["thinking"] = thinking
    return options


@app.get("/api/conversations")
async def list_conversations(request: Request, response: Response, after_reply: UUID | None = None) -> list[dict]:
    response.headers["Cache-Control"] = "no-store"
    if after_reply is None:
        owner = guest_owner(request)
        if owner is None:
            return []
    else:
        # Stop closes the stream before the interrupted turn has necessarily been saved.
        owner, _ = require_chat(request, after_reply)
        conversation = request.app.state.conversations.get(after_reply)
        if conversation is not None:
            try:
                await asyncio.wait_for(conversation.wait_for_reply(), timeout=LIMITS.reply_settle_s)
            except TimeoutError:
                raise HTTPException(409, "The previous reply is still finishing.") from None
    return request.app.state.chat_store.list_chats(owner)


@app.post("/api/conversations", status_code=201)
async def create_conversation(request: Request, response: Response, choice: ChatChoice | None = None) -> dict[str, UUID]:
    require_same_origin(request)
    state = request.app.state
    model = state.llm_pool.model
    if choice is not None and choice.model is not None:
        await require_loaded_model(state.llm_pool, choice.model, include_remote=is_direct_local_request(request))
        model = choice.model
    cutoff = monotonic() - CONVERSATION_IDLE_S
    for conversation_id, conversation in list(state.conversations.items()):
        if conversation.idle_before(cutoff):
            del state.conversations[conversation_id]
    conversation_id = uuid4()
    owner, token = state.chat_store.create_chat(guest_owner(request), str(conversation_id), model)
    if token is not None:
        response.set_cookie(
            GUEST_COOKIE, token, max_age=GUEST_AGE_S, httponly=True, secure=True, samesite="lax",
        )
    response.headers["Cache-Control"] = "no-store"
    live_chat(state, owner, conversation_id, model)
    return {"id": conversation_id}


@app.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: UUID, request: Request, response: Response) -> dict:
    owner, chat = require_chat(request, conversation_id)
    state = request.app.state
    chat_id = str(conversation_id)
    attachments = getattr(state, "attachments", None)
    response.headers["Cache-Control"] = "no-store"
    return {
        **chat,
        "model": chat["model"] or state.llm_pool.model,
        "turns": [asdict(turn) for turn in state.chat_store.turns(owner, chat_id)],
        **({"files": attachments.list_files(owner, chat_id)} if attachments and is_direct_local_request(request) else {}),
        **({"jobs": state.chat_store.transcription_jobs(chat_id)} if state.transcription is not None else {}),
    }


@app.put("/api/conversations/{conversation_id}/model", status_code=204)
async def select_model(conversation_id: UUID, choice: ModelChoice, request: Request) -> Response:
    require_same_origin(request)
    require_chat(request, conversation_id)
    state = request.app.state
    await require_loaded_model(state.llm_pool, choice.model, include_remote=is_direct_local_request(request))
    owner, _ = require_chat(request, conversation_id)
    conversation = state.conversations.get(conversation_id)
    if conversation is not None and conversation.active:
        raise HTTPException(409, "Stop the active reply or voice session before changing model.")
    if not state.chat_store.set_model(owner, str(conversation_id), choice.model):
        raise HTTPException(404, "Chat not found.")
    if conversation is not None:
        conversation.model = choice.model
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.get("/api/conversations/{conversation_id}/files")
async def list_files(conversation_id: UUID, request: Request, response: Response) -> list[dict]:
    owner, _ = require_chat(request, conversation_id)
    if not is_direct_local_request(request):
        raise HTTPException(404, "Files not found.")
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.attachments.list_files(owner, str(conversation_id))


def upload_name(request: Request) -> str:
    values = request.headers.getlist("x-upload-name")
    if len(values) != 1 or "name" in request.query_params:
        raise HTTPException(422, "Send one encoded file name in X-Upload-Name.")
    try:
        name = unquote(values[0], errors="strict")
    except UnicodeError:
        raise HTTPException(422, "Invalid file name.") from None
    if not name or len(name) > LIMITS.upload_name_chars or not name.isprintable():
        raise HTTPException(422, "Invalid file name.")
    return name


@app.post("/api/conversations/{conversation_id}/files", status_code=201)
async def upload_csv(
    conversation_id: UUID, request: Request, response: Response,
) -> dict:
    require_same_origin(request)
    owner, _ = require_chat(request, conversation_id)
    if not csv_input_enabled(request):
        raise HTTPException(403, "CSV uploads require local Python file access.")
    name = upload_name(request)
    state = request.app.state
    conversation = state.conversations.get(conversation_id)
    if conversation is not None and conversation.active:
        raise HTTPException(409, "Wait for the active reply or voice session before attaching a file.")
    length = request.headers.get("content-length", "")
    if length.isdecimal() and (len(length) > 10 or int(length) > MAX_CSV_BYTES):
        raise HTTPException(413, f"CSV files can be up to {MAX_CSV_BYTES:,} bytes.")
    chat_id = str(conversation_id)
    file_id = uuid4()
    try:
        with state.attachments.reserve_csv(owner, chat_id):
            name = csv_name(name)
            size = 0
            with state.attachments.storage.stage(file_id) as source:
                async with asyncio.timeout(LIMITS.upload_timeout_s):
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > MAX_CSV_BYTES:
                            raise HTTPException(413, f"CSV files can be up to {MAX_CSV_BYTES:,} bytes.")
                        source.write(chunk)
                source.seek(0)
                await while_connected(request, inspect_csv(state.sandbox_pool, source, size, owner=owner))
                if not state.attachments.publish_staged_upload(
                    owner, chat_id, file_id, name=name, format="csv", size=size,
                ):
                    raise HTTPException(404, "Chat not found.")
    except CSVWriteBusy as exc:
        raise HTTPException(503, str(exc)) from exc
    except CSVStorageFull as exc:
        raise HTTPException(429, str(exc)) from exc
    except InvalidCSV as exc:
        raise HTTPException(422, str(exc)) from exc
    except ClientDisconnect as exc:
        raise HTTPException(499, "Upload disconnected.") from exc
    except SandboxError as exc:
        if exc.reason in SANDBOX_BUSY_REASONS:
            raise HTTPException(503, str(exc)) from exc
        logger.warning("CSV inspection failed (%s)", exc.reason or "invalid_result")
        raise HTTPException(503, "The CSV could not be inspected or saved.") from exc
    except (OSError, sqlite3.Error, TimeoutError, AttachmentError) as exc:
        logger.warning("CSV upload failed before acceptance (%s)", type(exc).__name__)
        raise HTTPException(503, "The CSV could not be inspected or saved.") from exc
    response.headers["Cache-Control"] = "no-store"
    return {"id": file_id, "name": name}


@app.get("/api/conversations/{conversation_id}/files/{file_id}/download")
async def download_file(conversation_id: UUID, file_id: UUID, request: Request) -> AttachmentDownload:
    owner, _ = require_chat(request, conversation_id)
    if not is_direct_local_request(request):
        raise HTTPException(404, "File not found.")
    result = request.app.state.attachments.open(owner, str(conversation_id), file_id)
    if result is None:
        raise HTTPException(404, "File not found.")
    return AttachmentDownload(*result)


@app.delete("/api/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: UUID, request: Request) -> Response:
    require_same_origin(request)
    owner, _ = require_chat(request, conversation_id)
    state = request.app.state
    conversation = state.conversations.get(conversation_id)
    attachments = getattr(state, "attachments", None)
    if attachments is not None and attachments.csv_write_chat == str(conversation_id):
        raise HTTPException(409, "Wait for the CSV to finish saving before deleting this chat.")
    if conversation is not None and conversation.active:
        raise HTTPException(409, "Stop the active reply or voice session before deleting this chat.")
    audio_ids = state.chat_store.audio_ids(str(conversation_id)) if state.transcription is not None else []
    file_ids = state.chat_store.delete_chat(owner, str(conversation_id))
    if file_ids is None:
        raise HTTPException(404, "Chat not found.")
    state.conversations.pop(conversation_id, None)
    if file_ids:
        state.attachments.reclaim(file_ids)
    for attachment_id in audio_ids:
        state.transcription.remove_audio(attachment_id)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


def require_transcription(request: Request) -> Transcriptions:
    transcription = request.app.state.transcription
    if transcription is None or not is_direct_local_request(request):
        raise HTTPException(404, "Audio transcription is not configured.")
    return transcription


async def while_connected(request: Request, operation: Coroutine[Any, Any, T]) -> T:
    async def wait_for_disconnect():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    inspection = asyncio.create_task(operation)
    disconnect = asyncio.create_task(wait_for_disconnect())
    try:
        await asyncio.wait({inspection, disconnect}, return_when=asyncio.FIRST_COMPLETED)
        if disconnect.done():
            disconnect.result()
            raise HTTPException(499, "Upload disconnected.")
        return inspection.result()
    finally:
        inspection.cancel()
        disconnect.cancel()
        await asyncio.gather(inspection, disconnect, return_exceptions=True)


@app.post("/api/conversations/{conversation_id}/attachments", status_code=201)
async def upload_audio(
    conversation_id: UUID, request: Request,
) -> Response:
    require_same_origin(request)
    owner, _ = require_chat(request, conversation_id)
    transcription = require_transcription(request)
    name = Path(upload_name(request).replace("\\", "/")).name
    if not name.lower().endswith(".mp3"):
        raise HTTPException(415, "Attach an MP3 file.")
    length = request.headers.get("content-length", "")
    if length.isdecimal() and (len(length) > 10 or int(length) > MAX_AUDIO_BYTES):
        raise HTTPException(413, f"MP3 files can be up to {MAX_AUDIO_BYTES:,} bytes.")
    attachment_id = str(uuid4())
    path = transcription.audio_path(attachment_id)
    try:
        transcription.reserve_audio(owner, attachment_id)
    except ValueError as exc:
        raise HTTPException(429, str(exc)) from exc
    stored = False
    size = 0
    try:
        try:
            async with asyncio.timeout(LIMITS.mp3_upload_timeout_s):
                with path.open("xb") as audio:
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > MAX_AUDIO_BYTES:
                            raise HTTPException(413, f"MP3 files can be up to {MAX_AUDIO_BYTES:,} bytes.")
                        audio.write(chunk)
        except TimeoutError:
            raise HTTPException(408, "MP3 upload timed out.") from None
        except ClientDisconnect:
            raise HTTPException(499, "Upload disconnected.") from None
        try:
            duration = await while_connected(request, transcription.inspect_audio(path, owner=owner))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except SandboxError as exc:
            detail = str(exc) if exc.reason in SANDBOX_BUSY_REASONS else "The audio file could not be inspected."
            raise HTTPException(503, detail) from exc
        except (OSError, TimeoutError) as exc:
            raise HTTPException(503, "The audio file could not be inspected.") from exc
        stored = transcription.store.add_audio(owner, str(conversation_id), attachment_id, name, duration)
        if not stored:
            raise HTTPException(404, "Chat not found.")
    finally:
        transcription.pending_audio.pop(attachment_id, None)
        if not stored:
            path.unlink(missing_ok=True)
    return Response(json.dumps({"id": attachment_id, "name": name}), status_code=201,
                    media_type="application/json", headers={"Cache-Control": "no-store"})


@app.get("/api/conversations/{conversation_id}/jobs/{job_id}")
async def get_transcription(conversation_id: UUID, job_id: str, request: Request, response: Response) -> dict:
    require_chat(request, conversation_id)
    transcription = require_transcription(request)
    job = transcription.store.transcription_job(str(conversation_id), job_id)
    if job is None:
        raise HTTPException(404, "Transcription job not found.")
    response.headers["Cache-Control"] = "no-store"
    return await transcription.status(job)


@app.get("/api/conversations/{conversation_id}/jobs/{job_id}/download")
async def download_transcript(conversation_id: UUID, job_id: str, request: Request) -> Response:
    require_chat(request, conversation_id)
    transcription = require_transcription(request)
    job = transcription.store.transcription_job(str(conversation_id), job_id)
    if job is None or job["state"] != "completed":
        raise HTTPException(404, "Transcript not available.")
    name = quote(Path(job["name"]).stem + ".txt", safe="")
    return Response(job["transcript"], media_type="text/plain", headers={
        "Cache-Control": "no-store", "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
    })


@app.post("/api/conversations/{conversation_id}/messages")
async def send_message(
    conversation_id: UUID, message: MessageRequest, request: Request
) -> StreamingResponse:
    require_same_origin(request)
    owner, chat = require_chat(request, conversation_id)
    if len(message.text) > MAX_MESSAGE_CHARS:
        raise HTTPException(422, f"Messages can contain up to {MAX_MESSAGE_CHARS:,} characters.")
    text = message.text.strip()
    if not text:
        raise HTTPException(422, "Enter a message.")
    state = request.app.state
    attachments = getattr(state, "attachments", None)
    file_ids = tuple(str(file_id) for file_id in message.file_ids)
    python_csv = csv_input_enabled(request)
    if file_ids and not python_csv:
        raise HTTPException(403, "CSV input requires local Python file access.")
    chat_id = str(conversation_id)
    csv_file = message.file_ids[0] if file_ids else None
    notes = []
    if csv_file is not None:
        record = state.chat_store.file(owner, chat_id, str(csv_file))
        if record is None or record["format"] != "csv":
            raise HTTPException(404, "CSV file not found.")
    elif python_csv:
        uploads = [file for file in state.chat_store.files(owner, chat_id)
                   if file["format"] == "csv" and file["kind"] == "upload"]
        if len(uploads) == 1:
            csv_file = UUID(uploads[0]["id"])
        elif len(uploads) > 1:
            notes.append(prompts.DEFAULT_CSV_SELECTION_REQUIRED)
    if csv_file is not None:
        notes.append(prompts.DEFAULT_CSV_ATTACHMENT)
    conversation = live_chat(state, owner, conversation_id, chat["model"])
    conversation.last_activity = monotonic()
    attachment_id = str(message.attachment_id) if message.attachment_id is not None else None
    request_id = str(message.request_id) if message.request_id is not None else None
    direct_local = is_direct_local_request(request)
    transcription = state.transcription if direct_local else None
    turn_id = None

    def accept() -> Deferred:
        nonlocal turn_id
        try:
            job_id, state, new_turn_id = transcription.store.accept_transcription(
                owner, chat_id, attachment_id,
                ChatTurn(text, prompts.DEFAULT_TRANSCRIPTION_ACCEPTED, conversation.model, [], request_id=request_id),
                transcription.queue_timeout(),
            )
        except (ValueError, sqlite3.Error) as exc:
            raise ToolError("The transcription job could not be saved.") from exc
        if new_turn_id is not None:
            turn_id = new_turn_id
        return Deferred(job_id, state)

    def finish_deferred(turn: ChatTurn) -> ChatTurn | None:
        nonlocal turn_id
        if turn_id is None:
            return None
        turn = replace(turn, id=turn_id, assistant=turn.assistant or prompts.DEFAULT_TRANSCRIPTION_ACCEPTED)
        turn_id = None
        try:
            transcription.store.finish_transcription_turn(owner, chat_id, turn.id, turn)
        except sqlite3.Error:
            logger.exception("Could not finalize the reply linked to a transcription")
        return turn

    if attachment_id is not None:
        transcription = require_transcription(request)
        if transcription.store.audio(owner, chat_id, attachment_id) is None:
            raise HTTPException(404, "Audio attachment not found.")
        notes.append(f"Audio attachment ID for this message: {attachment_id}.")

    text_tools, creator = select_text_tools(
        getattr(state, "sandbox_pool", None) if direct_local else None, attachments,
        owner=owner, chat_id=chat_id, allow_csv_output=csv_enabled(request),
        csv_file=csv_file, audio_id=attachment_id,
        accept_transcription=accept if transcription is not None else None,
        voice_connected=lambda: conversation.voice_connections > 0,
        allow_bash=direct_local and getattr(state, "bash_enabled", False),
    )
    if transcription is not None:
        for job in transcription.store.transcription_jobs(chat_id)[-3:]:
            note = f"Audio job for attachment {job['attachment_id']}: {job['state']}."
            if job["summary"]:
                note += f" Transcript summary: {job['summary'][:LIMITS.summary_excerpt_chars]}"
            notes.append(note)

    model = conversation.model
    controls = await reply_controls(
        request.app.state.llm_pool, model, message.thinking, message.reasoning_effort, include_remote=direct_local,
    )

    async def lines():
        if state.chat_store.get_chat(owner, chat_id) is None:
            yield json.dumps({"type": "error", "message": "The chat changed. Reopen it and try again."}) + "\n"
            return
        if attachments is not None and attachments.csv_write_chat == chat_id:
            yield json.dumps({"type": "error", "message": "A file is being saved in this chat. Try again shortly."}) + "\n"
            return
        if conversation.model != model:
            yield json.dumps({"type": "error", "message": "The selected model changed. Send the message again."}) + "\n"
            return
        if csv_file is not None and state.chat_store.file(owner, chat_id, str(csv_file)) is None:
            yield json.dumps({"type": "error", "message": "The selected CSV is unavailable."}) + "\n"
            return
        if direct_local and any(file["format"] == "csv" for file in state.chat_store.files(owner, chat_id)):
            yield json.dumps({"type": "csv_files"}) + "\n"
        committed_file = None

        def has_output() -> bool:
            return creator is not None and creator.output is not None

        def save_message_turn(turn: ChatTurn) -> None:
            nonlocal committed_file
            turn = replace(turn, request_id=request_id)
            if creator is not None and csv_file is not None and not turn.file_ids and any(
                event.get("name") in {"run_python", "bash"} and event.get("status") == "completed"
                for event in turn.tool_activity
            ):
                turn = replace(turn, file_ids=(str(csv_file),))
            if creator is None or turn.interrupted or creator.output is None:
                conversation.save_turn(turn)
                return
            try:
                committed_file = state.attachments.save_csv_output(
                    owner, chat_id, turn, creator.output.name, creator.output.data,
                )
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Could not save an OmniChat CSV result (%s)", type(exc).__name__)
                raise PoolError("The reply and CSV could not be saved.") from exc

        try:
            handlers = select_reply_tools(
                getattr(state, "web_search", None),
                follow_up=bool(conversation.messages), other_tools=text_tools,
            )
            async with aclosing(conversation.reply(
                request.app.state.llm_pool, text, handlers=handlers, turn_notes="\n".join(notes),
                finish_deferred=finish_deferred if attachment_id is not None else None,
                controls=controls, trace_pool=direct_local and "dev" in request.query_params,
                file_ids=file_ids, save_turn=save_message_turn,
                close_tools=has_output if creator is not None else None,
            )) as events:
                async for event in events:
                    if event["type"] == "done" and committed_file is not None:
                        yield json.dumps({"type": "reply_file", "file": committed_file}) + "\n"
                    yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            if creator is not None:
                creator.close()

    return ReplyResponse(
        lines(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store, no-transform"},
    )


@app.websocket("/api/conversations/{conversation_id}/voice")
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
    attachments = getattr(state, "attachments", None)
    if (result is None
            or attachments is not None and attachments.csv_write_chat == str(conversation_id)):
        await socket.close(code=1008)
        return
    owner, chat = result
    conversation = live_chat(state, owner, conversation_id, chat["model"])

    conversation.voice_connections += 1
    try:
        await socket.accept()
        try:
            controls = await reply_controls(
                state.llm_pool, conversation.model, thinking, reasoning_effort,
                include_remote=is_direct_local_request(socket),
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

        session = VoiceSession(
            socket, conversation, state.asr_pool, state.llm_pool, settings, state.tts_pool,
            language=None if language == "auto" else language or settings.language,
            controls=controls, web_search=getattr(state, "web_search", None),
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


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
    response = await http_exception_handler(request, exc)
    if request.url.path.startswith("/api/temporary/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def temporary_public_request(request: Request) -> bool:
    state = request.app.state
    origin = getattr(state, "public_origin", None)
    options = state.temporary.options
    if not origin or options.public_origin != origin or not options.verified_models:
        return False
    return (on_loopback_listener(request)
            and request.headers.getlist("host") == [origin.removeprefix("https://")]
            and request.headers.getlist("x-forwarded-proto") == ["https"])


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


@app.post("/api/temporary/start")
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
    response = JSONResponse(result, status_code=201 if "key" in result else 409, headers={"Cache-Control": "no-store"})
    if token:
        response.set_cookie(GUEST_COOKIE, token, max_age=GUEST_AGE_S, httponly=True, secure=True, samesite="lax")
    return response


@app.post("/api/temporary/end")
async def end_temporary(request: Request) -> Response:
    temporary_session(request)
    request.app.state.temporary.end(request.headers["x-temporary-key"])
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.post("/api/temporary/status")
async def temporary_status(request: Request) -> Response:
    session = temporary_session(request)
    request_id = request.headers.get("x-reply-id")
    result = {"idle_s": max(0, session.expires - monotonic()), "busy": session.writing}
    if request_id and not session.writing:
        try:
            request_id = str(UUID(request_id))
        except ValueError:
            raise HTTPException(422, "Invalid reply ID.") from None
        result.update(session.outcome(request_id))
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.post("/api/temporary/files")
async def temporary_upload(request: Request) -> Response:
    session = temporary_session(request)
    state = request.app.state
    if not temporary_csv_input(request):
        raise HTTPException(403, "CSV uploads are unavailable in Temporary Chat.")
    if session.writing:
        raise HTTPException(409, "Wait for the current operation to finish.")
    try:
        name = csv_name(upload_name(request))
        length = request.headers.get("content-length", "")
        if length.isdecimal() and (len(length) > 10 or int(length) > MAX_CSV_BYTES):
            raise HTTPException(413, f"CSV files can be up to {MAX_CSV_BYTES:,} bytes.")
        with session.operation(write=True), session.files.reserve_csv(session.owner, session.id), BytesIO() as data:
            async with asyncio.timeout(LIMITS.upload_timeout_s):
                async for chunk in request.stream():
                    if data.tell() + len(chunk) > MAX_CSV_BYTES:
                        raise HTTPException(413, f"CSV files can be up to {MAX_CSV_BYTES:,} bytes.")
                    data.write(chunk)
            size = data.tell()
            data.seek(0)
            await while_connected(request, inspect_csv(state.sandbox_pool, data, size, owner=session.owner))
            temporary_session(request)
            record = session.files.publish(name, data.getvalue())
            session.touch()
            return JSONResponse(record, status_code=201, headers={"Cache-Control": "no-store"})
    except CSVStorageFull as exc:
        raise HTTPException(429, str(exc)) from exc
    except InvalidCSV as exc:
        raise HTTPException(422, str(exc)) from exc
    except ClientDisconnect:
        raise HTTPException(499, "Upload disconnected.") from None
    except asyncio.CancelledError:
        if not session.closed:
            raise
        raise HTTPException(404, "Temporary Chat ended.") from None
    except CSVWriteBusy as exc:
        raise HTTPException(503, str(exc)) from exc
    except (AttachmentError, SandboxError, TimeoutError, OSError):
        raise HTTPException(503, "The CSV could not be inspected.") from None


class TemporaryDownload(AttachmentDownload):
    def __init__(self, session, record, file):
        super().__init__(record, file)
        self.session = session

    async def __call__(self, scope, receive, send):
        with self.session.operation(write=False):
            self.session.touch()
            try:
                await super().__call__(scope, receive, send)
            except asyncio.CancelledError:
                if not self.session.closed:
                    raise
                raise ClientDisconnect() from None


@app.post("/api/temporary/download")
async def temporary_download(request: Request) -> Response:
    session = temporary_session(request)
    if session.public:
        raise HTTPException(404, "File not found.")
    try:
        file_id = UUID(request.headers["x-file-id"])
    except (KeyError, ValueError):
        raise HTTPException(404, "File not found.") from None
    result = session.files.open(session.owner, session.id, file_id)
    if result is None:
        raise HTTPException(404, "File not found.")
    return TemporaryDownload(session, *result)


@app.post("/api/temporary/messages")
async def temporary_message(request: Request) -> Response:
    session = temporary_session(request)
    state = request.app.state
    options = state.temporary.options
    if session.writing:
        raise HTTPException(409, "Wait for the current operation to finish.")
    payload = bytearray()
    try:
        with session.operation(write=True):
            async with asyncio.timeout(LIMITS.upload_timeout_s):
                async for chunk in request.stream():
                    # JSON can encode one Unicode character as two escaped surrogates.
                    if len(payload) + len(chunk) > MAX_MESSAGE_CHARS * 12 + LIMITS.message_envelope_bytes:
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
    if not text or len(message.text) > MAX_MESSAGE_CHARS or message.attachment_id is not None:
        raise HTTPException(422, f"Enter a text message of up to {MAX_MESSAGE_CHARS:,} characters.")
    if (state.llm_pool.is_remote_chat_model(message.model)
            or (options.verified_models is not None and message.model not in options.verified_models)):
        raise HTTPException(403, "Temporary Chat requires a verified local model.")
    csv_input = temporary_csv_input(request)
    file_id = message.file_ids[0] if message.file_ids else None
    if file_id and (not csv_input or str(file_id) not in session.files.records):
        raise HTTPException(404, "CSV file not found.")
    request_id = str(message.request_id)

    async def lines():
        try:
            temporary_session(request)
            if session.writing or request_id in session.turns:
                raise HTTPException(409, "This reply is active or already complete.")
            with session.operation(write=True):
                controls = await reply_controls(
                    state.llm_pool, message.model, message.thinking, message.reasoning_effort, include_remote=False,
                )
                if controls.get("allow_remote"):
                    raise HTTPException(403, "Temporary Chat requires a local model.")
                temporary_session(request)
                session.charge({"text": text, "request_id": request_id, "model": message.model,
                                "file_ids": [str(file_id)] if file_id else []})
                session.turns[request_id] = None
                session.touch()
                async with aclosing(session.reply(
                    state, model=message.model, text=text, request_id=request_id, controls=controls,
                    csv_file=file_id, csv_input=csv_input, csv_output=options.create_csv and csv_enabled(request),
                    options=options,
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
