import asyncio
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
import fcntl
from hashlib import blake2s
import logging
import json
import os
from pathlib import Path
import sqlite3
import stat
from time import monotonic
from typing import BinaryIO, Literal
from urllib.parse import quote, unquote_to_bytes
from uuid import UUID, uuid4

import grpc
import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect, HTTPConnection
from starlette.types import Receive, Scope, Send

from app.config import (
    LIMITS, LOOPBACK_PORT, SANDBOX_CHAT_JSON, ChatSettings, TemporaryChatOptions, VoiceSettings, load_deepseek_key,
    load_public_origin, load_settings,
)
from app.conversation.controller import Conversation, default_chat_settings
from app.conversation.live_voice import VOICE_LANGUAGE_PATTERN, VoiceSession
from app.conversation.model import ChatTurn
from app.conversation.model_switch import ModelSwitch, ModelSwitchError, loadable_models
from app.conversation.store import GUEST_AGE_S, ChatLimit, ChatStore
from app.conversation.temporary import Session, SessionFull, TemporaryChats
from app.conversation.tool_selection import select_reply_tools
from app.files import ChatFiles, InvalidUploadName, TemporaryFiles, UploadLimit
from app.tools.contract import ReplyTool
from app.tools.web_search import WebSearch
from app.upstreams.asr.pool import ASRPool, ASRPoolError
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.sandbox.files import MAX_ENTRIES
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
INSTANCE_ID = uuid4().hex
logger = logging.getLogger(__name__)


class ChatMessage(BaseModel, extra="forbid"):
    text: str
    request_id: UUID | None = None
    thinking: Literal["enabled", "disabled"] | None = None
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=LIMITS.reasoning_effort_chars)
    uploads: list[str] = Field(default_factory=list, max_length=MAX_ENTRIES)


class TemporaryMessage(ChatMessage):
    model: str = Field(min_length=1, max_length=LIMITS.model_name_chars)
    request_id: UUID


class ModelChoice(BaseModel):
    model: str = Field(max_length=LIMITS.model_name_chars)


class ChatChoice(BaseModel, extra="forbid"):
    model: str | None = Field(default=None, max_length=LIMITS.model_name_chars)
    settings: ChatSettings = Field(default_factory=default_chat_settings)


def download_headers(filename: str, size: int) -> dict[str, str]:
    return {
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename, safe=""),
        "Content-Length": str(size),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
        "Accept-Ranges": "none",
    }


class DownloadResponse(StreamingResponse):
    def __init__(self, source: BinaryIO, filename: str, resources: AsyncExitStack):
        self.resources = resources
        resources.enter_context(source)
        super().__init__(iter(lambda: source.read(64 * 1024), b""), media_type="application/octet-stream",
                         headers=download_headers(filename, os.fstat(source.fileno()).st_size))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with self.resources, asyncio.timeout(LIMITS.download_timeout_s):
            await super().__call__(scope, receive, send)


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


async def expire_saved_chats(state) -> None:
    store = state.chat_store
    pending = await run_in_threadpool(store.expire_guests)
    for chat_id in pending:
        state.conversations.pop(UUID(chat_id), None)
        async with store.file_lock(chat_id):
            try:
                await run_in_threadpool(store.finish_deletion, chat_id)
            except (OSError, sqlite3.Error):
                logger.warning("Chat file cleanup failed. Will retry at the next sweep.")


async def sweep_saved_chats(state, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            await asyncio.wait_for(stopping.wait(), timeout=3600)
        except TimeoutError:
            try:
                await expire_saved_chats(state)
            except sqlite3.Error:
                logger.exception("Could not expire saved chats.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.public_origin = load_public_origin()
    pool_url = os.environ.get("OMNICHAT_LLM_POOL_URL", "http://127.0.0.1:8011")
    settings = load_settings()
    app.state.new_chat_models = settings["llm_pool"]["new_chat_models"]
    locked_model = settings["llm_pool"]["locked_model"]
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
            client, locked_model,
            remote_chat_models=settings["llm_pool"]["remote_chat_models"],
            reasoning_defaults=settings["llm_pool"]["reasoning_defaults"],
            use_recommended_decoding=settings["llm_pool"]["use_recommended_decoding"],
        )
        app.state.model_switch = ModelSwitch(app.state.llm_pool, locked_model) if locked_model else None
        app.state.asr_pool = ASRPool(asr_client, float(asr_settings["timeout_s"]))
        app.state.voice_settings = VoiceSettings(settings["live"])
        app.state.tts_pool = None
        if tts_settings["target"]:
            channel = await stack.enter_async_context(grpc.aio.insecure_channel(tts_settings["target"]))
            app.state.tts_pool = TTSPool(channel, tts_settings)
        app.state.web_search = None
        app.state.sandbox_pool = SandboxPool.configured() if python_pilot == "1" else None
        app.state.public_files = (os.environ.get("OMNICHAT_PUBLIC_FILES") == "1"
                                  and client.base_url.host in {"127.0.0.1", "::1"})
        app.state.bash_enabled = os.environ.get("OMNICHAT_RUN_BASH") == "1"
        if search_key := load_deepseek_key(settings["web_search"]["env_file"]):
            search_client = await stack.enter_async_context(httpx.AsyncClient(
                base_url="https://api.deepseek.com", trust_env=False,
                headers={"Authorization": f"Bearer {search_key}"},
                timeout=LIMITS.search_timeout_s,
            ))
            app.state.web_search = WebSearch(search_client)
        app.state.conversations = {}
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        database = Path(os.environ.get("OMNICHAT_CHAT_DB") or data_home / "omni-chat/chats.sqlite3")
        database = database.expanduser().resolve()
        static = STATIC_DIR.resolve()
        if database.is_relative_to(static) or static.is_relative_to(database.parent / "files"):
            raise RuntimeError("The chat store and its files must stay outside the static directory.")
        database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = database.parent.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid()
                or directory.st_mode & 0o077):
            raise RuntimeError(
                f"OmniChat rejected {database.parent}. "
                "Choose a private database directory owned by the service user (mode 0700)."
            )
        lock = os.open(database.with_name(database.name + ".lock"),
                       os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        stack.callback(os.close, lock)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise RuntimeError("The chat store lock must be a private regular file owned by OmniChat.")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another OmniChat process already owns this store.") from exc
        app.state.chat_store = ChatStore(database)
        await expire_saved_chats(app.state)
        app.state.temporary = None
        temporary_task = None
        if temporary.enabled and client.base_url.host not in {"127.0.0.1", "::1"}:
            logger.error("Temporary Chat requires a loopback LLM Pool endpoint.")
        elif temporary.enabled:
            app.state.temporary = TemporaryChats(temporary)
            temporary_task = asyncio.create_task(app.state.temporary.run())
        stopping = asyncio.Event()
        sweep = asyncio.create_task(sweep_saved_chats(app.state, stopping))
        try:
            yield
        finally:
            stopping.set()
            await sweep
            if temporary_task is not None:
                app.state.temporary.close()
                temporary_task.cancel()
                await asyncio.gather(temporary_task, return_exceptions=True)


class ChatAssets(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        # A worker inherits its script response's policy.
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            exc.headers = {**(exc.headers or {}), "Content-Security-Policy": CHAT_CONTENT_SECURITY_POLICY}
            raise
        response.headers["Content-Security-Policy"] = CHAT_CONTENT_SECURITY_POLICY
        return response


app = FastAPI(title="OmniChat", lifespan=lifespan)
app.mount("/assets/{revision}", ChatAssets(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def home(request: Request) -> HTMLResponse:
    revision = blake2s(digest_size=8)
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file():
            stat = path.stat()
            revision.update(f"{path.relative_to(STATIC_DIR)}:{stat.st_mtime_ns}:{stat.st_size}\n".encode())
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    public_origin = getattr(request.app.state, "public_origin", None)
    if public_origin and request.headers.getlist("host") == [public_origin.removeprefix("https://")]:
        html = html.replace('data-public-chat="0"', 'data-public-chat="1"')
    if files_enabled(request):
        html = html.replace('data-files="0"', 'data-files="1"')
    days = LIMITS.guest_days
    seconds = LIMITS.temporary_idle_s
    amount, unit = (seconds, "second") if seconds % 60 else (seconds // 60, "minute")
    return HTMLResponse(
        html.replace("{{MESSAGE_CHARS}}", str(MAX_MESSAGE_CHARS))
        .replace("{{INSTANCE_ID}}", INSTANCE_ID)
        .replace("{{GUEST_RETENTION}}", f"{days} day{'s' if days != 1 else ''}")
        .replace("{{TEMPORARY_IDLE}}", f"{amount} {unit}{'s' if amount != 1 else ''}")
        .replace("/static/", f"/assets/{revision.hexdigest()}/"),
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


def public_request(request: HTTPConnection) -> bool:
    origin = getattr(request.app.state, "public_origin", None)
    return bool(origin and on_loopback_listener(request)
                and request.headers.getlist("host") == [origin.removeprefix("https://")]
                and request.headers.getlist("x-forwarded-proto") == ["https"])


def files_enabled(request: HTTPConnection) -> bool:
    state = request.app.state
    return (getattr(state, "sandbox_pool", None) is not None
            and (is_direct_local_request(request) or (getattr(state, "public_files", False) and public_request(request))))


def file_restriction(request: HTTPConnection) -> str | None:
    if files_enabled(request):
        return None
    return "server" if getattr(request.app.state, "sandbox_pool", None) is None else "profile"


def valid_file_url(request: Request) -> bool:
    # Require exactly one lossless decode and literal separators between components.
    raw = request.scope.get("raw_path")
    return bool(raw and b"%2f" not in raw.lower() and unquote_to_bytes(raw) == request.scope["path"].encode())


def reply_tools(
    connection: HTTPConnection, owner: str, conversation: Conversation, *, chat_id: str | None = None,
    temporary: TemporaryChatOptions | None = None, files: ChatFiles | TemporaryFiles | None = None,
) -> list[ReplyTool]:
    state = connection.app.state
    runner = state.sandbox_pool if files_enabled(connection) else None
    public = public_request(connection)
    if runner and chat_id and temporary is None:
        files = state.chat_store.files_for(owner, chat_id, public=public)
    return select_reply_tools(
        state.web_search, owner=owner, first_source=conversation.next_source,
        runner=runner, files=files, public=public,
        allow_python=temporary is None or temporary.python,
        allow_bash=state.bash_enabled and (temporary is None or temporary.bash),
    )


def guest_owner(connection: HTTPConnection) -> str | None:
    return connection.app.state.chat_store.owner(connection.cookies.get(GUEST_COOKIE))


def set_guest_cookie(response: Response, token: str, age: int = GUEST_AGE_S) -> None:
    response.set_cookie(GUEST_COOKIE, token, max_age=age, httponly=True, secure=True, samesite="lax")
    response.headers.setdefault("Cache-Control", "no-store")


def renew_guest(request: Request, response: Response, owner: str) -> None:
    if not request.app.state.chat_store.renew(owner):
        raise HTTPException(404, "Chat not found.")
    set_guest_cookie(response, request.cookies[GUEST_COOKIE])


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


def live_chat(state, owner: str, conversation_id: UUID, model: str) -> Conversation:
    conversation = state.conversations.get(conversation_id)
    if conversation is not None:
        return conversation

    def save_turn(turn: ChatTurn) -> None:
        try:
            state.chat_store.save_turn(owner, str(conversation_id), turn)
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


async def loaded_chat_models(pool: LLMPool, *, include_remote: bool = False) -> dict[str, dict]:
    try:
        return await pool.loaded_chat_models(include_remote=include_remote)
    except PoolError as exc:
        raise HTTPException(503, str(exc)) from exc


async def require_loaded_model(pool: LLMPool, model: str, *, include_remote: bool = False) -> dict:
    controls = (await loaded_chat_models(pool, include_remote=include_remote)).get(model)
    if controls is None or (not include_remote and controls.get("remote")):
        raise HTTPException(409, "That model is not available for chat. Select a loaded model.")
    return controls


def preferred_model(preferences: list[str], loaded: dict | list[str]) -> str | None:
    return next((name for name in preferences if name in loaded), None)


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
    preferences = request.app.state.new_chat_models
    default = preferred_model(preferences, models)
    result = {"default_model": default, "models": list(models), "model_controls": models,
              "unloaded_models": unloaded, "chat_defaults": default_chat_settings(),
              "transcript_blocked": file_restriction(request) if SANDBOX_CHAT_JSON else "server"}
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
    registry = getattr(request.app.state, "temporary", None)
    if registry is not None and (direct_local or temporary_public_request(request)):
        allowed = registry.options.verified_models
        eligible = [name for name in models if not catalog[name].get("remote")
                    and not pool.is_remote_chat_model(name) and (allowed is None or name in allowed)]
        result["temporary_chat"] = {
            "models": eligible, "default_model": preferred_model(preferences, eligible),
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


async def reply_controls(
    pool: LLMPool, model: str, thinking: str | None, reasoning_effort: str | None, *, include_remote: bool,
) -> dict[str, str | bool | int]:
    controls = await require_loaded_model(pool, model, include_remote=include_remote)
    options: dict[str, str | bool | int] = {
        "ordered_system_messages": controls["ordered_system_messages"],
        "max_output_tokens": controls["max_output_tokens"],
        "tool_loop_reasoning": controls["tool_loop_reasoning"],
    }
    if "context_limit_tokens" in controls:
        options["context_limit_tokens"] = controls["context_limit_tokens"]
    if controls.get("remote"):
        options["allow_remote"] = True
    elif controls.get("can_request_prompt"):
        options["can_request_prompt"] = True
    if reasoning_effort is None and thinking in (None, "default") and controls.get("reasoning_default"):
        if controls["reasoning_efforts"]:
            reasoning_effort = controls["reasoning_default"]
            thinking = None
        else:
            thinking = controls["reasoning_default"]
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
async def list_conversations(request: Request, response: Response) -> list[dict]:
    response.headers["Cache-Control"] = "no-store"
    owner = guest_owner(request)
    return request.app.state.chat_store.list_chats(owner) if owner else []


@app.post("/api/conversations/{conversation_id}/replies/{request_id}/status")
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


@app.post("/api/conversations", status_code=201)
async def create_conversation(request: Request, response: Response, choice: ChatChoice | None = None) -> dict:
    require_same_origin(request)
    state = request.app.state
    choice = choice or ChatChoice()
    if choice.model is not None:
        await require_loaded_model(state.llm_pool, choice.model, include_remote=is_direct_local_request(request))
        model = choice.model
    else:
        loaded = await loaded_chat_models(state.llm_pool, include_remote=is_direct_local_request(request))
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


@app.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: UUID, request: Request, response: Response) -> dict:
    owner, chat = require_chat(request, conversation_id)
    state = request.app.state
    chat_id = str(conversation_id)
    response.headers["Cache-Control"] = "no-store"
    return {
        **chat,
        "turns": [turn.for_browser() for turn in state.chat_store.turns(owner, chat_id)],
    }


@app.get("/api/conversations/{conversation_id}/settings")
async def get_chat_settings(conversation_id: UUID, request: Request, response: Response) -> ChatSettings:
    _, chat = require_chat(request, conversation_id)
    response.headers["Cache-Control"] = "no-store"
    return chat["settings"]


@app.put("/api/conversations/{conversation_id}/settings", status_code=204)
async def set_chat_settings(conversation_id: UUID, settings: ChatSettings, request: Request) -> None:
    require_same_origin(request)
    owner, _ = require_chat(request, conversation_id)
    if not request.app.state.chat_store.set_settings(owner, str(conversation_id), settings):
        raise HTTPException(404, "Chat not found.")


@app.get("/api/conversations/{conversation_id}/turns/{turn_id}")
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


@app.delete("/api/conversations/{conversation_id}/turns/{turn_id}")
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


@app.put("/api/conversations/{conversation_id}/input/{name}")
async def upload_input(conversation_id: UUID, name: str, request: Request, response: Response,
                       replace: bool = False) -> dict:
    require_same_origin(request)
    if not files_enabled(request):
        raise HTTPException(403, "Uploads are unavailable.")
    owner, chat = require_chat(request, conversation_id)
    if not valid_file_url(request):
        raise HTTPException(422, "Invalid filename.")
    files = request.app.state.chat_store.files_for(owner, chat["id"], public=public_request(request))
    try:
        async with asyncio.timeout(LIMITS.message_timeout_s):
            result = await receive_upload(request, files, name, replace)
    except TimeoutError:
        raise HTTPException(408, "Upload timed out.") from None
    if replace:
        result["file_changes"] = {"at": monotonic(), "paths": {"input/" + result["name"]: "updated"}}
    renew_guest(request, response, owner)
    return result


async def receive_upload(request: Request, files: ChatFiles | TemporaryFiles, name: str, replace: bool) -> dict:
    try:
        name = await files.upload(name, request.stream(), replace=replace)
    except FileExistsError:
        raise HTTPException(409, "That filename is already in use.") from None
    except UploadLimit as exc:
        raise HTTPException(413, str(exc) or "Chat files can use up to 64 MiB and 256 files and directories.") from None
    except InvalidUploadName as exc:
        raise HTTPException(422, str(exc)) from None
    except ValueError:
        raise HTTPException(422, "Invalid chat file.") from None
    except ClientDisconnect:
        raise HTTPException(499, "Upload disconnected.") from None
    except PermissionError:
        raise HTTPException(404, "Chat not found.") from None
    except OSError:
        raise HTTPException(503, "Could not confirm the upload.") from None
    return {"name": name}


def saved_files(request: Request, conversation_id: UUID) -> tuple[str, ChatFiles]:
    if (not files_enabled(request) or "x-temporary-key" in request.headers
            or request.headers.get("sec-fetch-site", "none") not in {"same-origin", "none"}
            or ("origin" in request.headers and not same_origin(request))):
        raise HTTPException(403, "Chat files are unavailable.")
    owner, chat = require_chat(request, conversation_id)
    return owner, request.app.state.chat_store.files_for(owner, chat["id"])


@app.get("/api/conversations/{conversation_id}/files")
async def list_files(conversation_id: UUID, request: Request) -> Response:
    _, files = saved_files(request, conversation_id)
    try:
        listing = await files.list_files()
    except PermissionError:
        raise HTTPException(404, "Chat not found.") from None
    except (OSError, ValueError):
        raise HTTPException(503, "Could not list chat files.") from None
    return JSONResponse(listing, headers={"Cache-Control": "no-store"})


@app.get("/api/conversations/{conversation_id}/input/{name}")
async def download_input(conversation_id: UUID, name: str, request: Request) -> StreamingResponse:
    return await download_file(request, conversation_id, "input", name)


@app.get("/api/conversations/{conversation_id}/output/{path:path}")
async def download_output(conversation_id: UUID, path: str, request: Request) -> StreamingResponse:
    return await download_file(request, conversation_id, "output", path)


async def download_file(request: Request, conversation_id: UUID, tree: str, path: str) -> StreamingResponse:
    owner, files = saved_files(request, conversation_id)
    if not valid_file_url(request):
        raise HTTPException(404, "File not found.")
    resources = AsyncExitStack()
    try:
        async with files.lock:
            quota = files.quota
            slots = (quota.public_downloads, quota.downloads) if public_request(request) else (quota.downloads,)
            for slot in slots:
                if slot.locked():
                    raise HTTPException(503, "Too many downloads. Try again later.")
                await resources.enter_async_context(slot)
            try:
                source = await run_in_threadpool(files.open_download, tree, path)
                # Order this snapshot against live file changes under the same chat lock.
                opened = monotonic()
            except (OSError, ValueError):
                raise HTTPException(404, "File not found.") from None
        response = DownloadResponse(source, path.rsplit("/", 1)[-1], resources)
        response.headers["X-File-Snapshot"] = str(opened)
        renew_guest(request, response, owner)
        return response
    except BaseException:
        await resources.aclose()
        raise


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


@app.delete("/api/conversations/{conversation_id}", status_code=204)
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


@app.post("/api/conversations/{conversation_id}/messages")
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
    direct_local = is_direct_local_request(request)
    model = conversation.model
    controls = await reply_controls(
        request.app.state.llm_pool, model, message.thinking, message.reasoning_effort, include_remote=direct_local,
    )

    async def lines():
        if not state.chat_store.owns_chat(owner, chat_id):
            yield json.dumps({"type": "error", "message": "The chat changed. Reopen it and try again."}) + "\n"
            return
        if conversation.model != model:
            yield json.dumps({"type": "error", "message": "The selected model changed. Send the message again."}) + "\n"
            return
        public = not direct_local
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
                controls=controls, settings=chat["settings"], file_restriction=file_restriction(request),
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


@app.post("/api/conversations/{conversation_id}/voice/cookie", status_code=204)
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
    if result is None:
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

        def spoken_settings() -> ChatSettings:
            current = state.chat_store.get_chat(owner, chat["id"])
            if current is None or not state.chat_store.renew(owner):
                raise RuntimeError("The voice chat has expired.")
            return current["settings"]

        session = VoiceSession(
            socket, conversation, state.asr_pool, state.llm_pool, settings, state.tts_pool,
            language=None if language == "auto" else language or settings.language,
            controls=controls, settings_for_reply=spoken_settings, public=not is_direct_local_request(socket),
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


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
    response = await http_exception_handler(request, exc)
    if (request.url.path.startswith("/api/temporary/")
            or request.scope.get("endpoint") in (list_files, download_input, download_output, get_turn, delete_last_turn)):
        response.headers["Cache-Control"] = "no-store"
    return response


def temporary_public_request(request: Request) -> bool:
    state = request.app.state
    origin = getattr(state, "public_origin", None)
    options = state.temporary.options
    if not origin or options.public_origin != origin or not options.verified_models:
        return False
    return public_request(request)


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
    state = request.app.state
    options = state.temporary.options
    return files_enabled(request) and (options.python or (options.bash and state.bash_enabled))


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


@app.put("/api/temporary/input")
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


@app.post("/api/temporary/output")
async def temporary_download(request: Request) -> Response:
    session, files, path = temporary_transfer(request)
    try:
        data = files.output(path)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "File not found.") from None
    session.touch()
    return TemporaryDownload(session, data, path.rsplit("/", 1)[-1])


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
    if "key" in result and temporary_files_enabled(request):
        result["files"] = True
    response = JSONResponse(result, status_code=201 if "key" in result else 409, headers={"Cache-Control": "no-store"})
    if token:
        set_guest_cookie(response, token)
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
    if request_id and session.writing:
        result["state"] = "running"
    if request_id and not session.writing:
        try:
            request_id = str(UUID(request_id))
        except ValueError:
            raise HTTPException(422, "Invalid reply ID.") from None
        result.update(session.outcome(request_id))
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@app.post("/api/temporary/messages")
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
                    handlers=reply_tools(request, session.owner, session.chat, temporary=options, files=files),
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
