from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import asdict
from hashlib import blake2s
import logging
import json
import os
from pathlib import Path
import sqlite3
from time import monotonic
from uuid import UUID, uuid4

import grpc
import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.requests import HTTPConnection
from starlette.types import Receive, Scope, Send

from app.config import VoiceSettings, load_deepseek_key, load_settings
from app.conversation.controller import ChatTurn, Conversation
from app.conversation.live_voice import VoiceSession
from app.conversation.store import GUEST_AGE_S, ChatStore
from app.tools.web_search import WebSearch
from app.upstreams.asr_pool import ASRPool, ASRPoolError
from app.upstreams.llm_pool import LLMPool, PoolError
from app.upstreams.tts_pool import TTSPool

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
CONVERSATION_IDLE_S = 24 * 60 * 60
MAX_MESSAGE_CHARS = 16_000
GUEST_COOKIE = "__Host-omnichat-guest"
logger = logging.getLogger(__name__)


class MessageRequest(BaseModel):
    text: str


class ModelChoice(BaseModel):
    model: str


class ReplyResponse(StreamingResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Close the reply and upstream stream even if sending a chunk was interrupted.
        async with aclosing(self.body_iterator):
            await super().__call__(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool_url = os.environ.get("OMNICHAT_LLM_POOL_URL", "http://127.0.0.1:8011")
    model = os.environ.get(
        "OMNICHAT_MODEL", "gemma-4-26b-a4b-it-nvidia-nvfp4-vllm-serve"
    )
    settings = load_settings()
    asr_settings = settings["asr_pool"]
    tts_settings = settings["tts_pool"]
    headers = {"Authorization": f"Bearer {asr_settings['token']}"} if asr_settings["token"] else {}
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(base_url=pool_url, timeout=httpx.Timeout(120.0, connect=5.0))
        )
        asr_client = await stack.enter_async_context(
            httpx.AsyncClient(base_url=asr_settings["base_url"], headers=headers, timeout=5.0)
        )
        app.state.llm_pool = LLMPool(client, model)
        app.state.asr_pool = ASRPool(asr_client, float(asr_settings["timeout_s"]))
        app.state.voice_settings = VoiceSettings(settings["live"])
        app.state.tts_pool = None
        if tts_settings["target"]:
            channel = await stack.enter_async_context(grpc.aio.insecure_channel(tts_settings["target"]))
            app.state.tts_pool = TTSPool(channel, tts_settings)
        app.state.web_search = None
        if search_key := load_deepseek_key(settings["web_search"]["env_file"]):
            search_client = await stack.enter_async_context(httpx.AsyncClient(
                base_url="https://api.deepseek.com",
                headers={"Authorization": f"Bearer {search_key}"},
                timeout=8.0,
            ))
            app.state.web_search = WebSearch(search_client, market=settings["web_search"]["market"])
        app.state.conversations = {}
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        db_path = os.environ.get("OMNICHAT_CHAT_DB") or data_home / "omni-chat/chats.sqlite3"
        app.state.chat_store = ChatStore(Path(db_path).expanduser())
        yield


app = FastAPI(title="OmniChat", lifespan=lifespan)
app.mount("/assets/{revision}", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def home() -> HTMLResponse:
    revision = blake2s(digest_size=8)
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file():
            stat = path.stat()
            revision.update(f"{path.relative_to(STATIC_DIR)}:{stat.st_mtime_ns}:{stat.st_size}\n".encode())
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(
        html.replace("/static/", f"/assets/{revision.hexdigest()}/"),
        headers={"Cache-Control": "no-store"},
    )


def same_origin(connection: HTTPConnection) -> bool:
    scheme = {"ws": "http", "wss": "https"}.get(connection.url.scheme, connection.url.scheme)
    return connection.headers.get("origin") == f"{scheme}://{connection.url.netloc}"


def require_same_origin(request: Request) -> None:
    if not same_origin(request):
        raise HTTPException(403, "Request origin does not match OmniChat.")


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

    conversation = Conversation(
        web_search=state.web_search, model=model or state.llm_pool.model, save_turn=save_turn,
    )
    conversation.restore(state.chat_store.turns(owner, str(conversation_id)))
    state.conversations[conversation_id] = conversation
    return conversation


async def loaded_chat_models(pool: LLMPool) -> list[str]:
    try:
        return await pool.loaded_chat_models()
    except PoolError as exc:
        raise HTTPException(503, str(exc)) from exc


async def require_loaded_model(pool: LLMPool, model: str) -> None:
    if model not in await loaded_chat_models(pool):
        raise HTTPException(409, "That model is not available for chat. Select a loaded model.")


@app.get("/api/models")
async def list_models(request: Request, response: Response) -> dict:
    pool = request.app.state.llm_pool
    models = await loaded_chat_models(pool)
    response.headers["Cache-Control"] = "no-store"
    return {"default_model": pool.model, "models": models}


@app.get("/api/conversations")
async def list_conversations(request: Request, response: Response) -> list[dict]:
    response.headers["Cache-Control"] = "no-store"
    owner = guest_owner(request)
    return request.app.state.chat_store.list_chats(owner) if owner is not None else []


@app.post("/api/conversations", status_code=201)
async def create_conversation(request: Request, response: Response, choice: ModelChoice | None = None) -> dict[str, UUID]:
    require_same_origin(request)
    state = request.app.state
    model = state.llm_pool.model
    if choice is not None:
        await require_loaded_model(state.llm_pool, choice.model)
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
    response.headers["Cache-Control"] = "no-store"
    return {
        **chat,
        "model": chat["model"] or request.app.state.llm_pool.model,
        "turns": [asdict(turn) for turn in request.app.state.chat_store.turns(owner, str(conversation_id))],
    }


@app.put("/api/conversations/{conversation_id}/model", status_code=204)
async def select_model(conversation_id: UUID, choice: ModelChoice, request: Request) -> Response:
    require_same_origin(request)
    owner, _ = require_chat(request, conversation_id)
    state = request.app.state
    await require_loaded_model(state.llm_pool, choice.model)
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
    require_same_origin(request)
    owner, _ = require_chat(request, conversation_id)
    state = request.app.state
    conversation = state.conversations.get(conversation_id)
    if conversation is not None and conversation.active:
        raise HTTPException(409, "Stop the active reply or voice session before deleting this chat.")
    if not state.chat_store.delete_chat(owner, str(conversation_id)):
        raise HTTPException(404, "Chat not found.")
    state.conversations.pop(conversation_id, None)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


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
    conversation = live_chat(request.app.state, owner, conversation_id, chat["model"])
    conversation.last_activity = monotonic()
    async def lines():
        async with aclosing(conversation.reply(request.app.state.llm_pool, text)) as events:
            async for event in events:
                yield json.dumps(event, ensure_ascii=False) + "\n"

    return ReplyResponse(
        lines(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store, no-transform"},
    )


@app.websocket("/api/conversations/{conversation_id}/voice")
async def voice_session(
    socket: WebSocket,
    conversation_id: UUID,
    language: str | None = Query(default=None, pattern=r"^(?:auto|[a-z]{2,3})$"),
) -> None:
    state = socket.app.state
    result = owned_chat(socket, conversation_id) if same_origin(socket) else None
    if result is None:
        await socket.close(code=1008)
        return
    owner, chat = result
    conversation = live_chat(state, owner, conversation_id, chat["model"])

    conversation.voice_connections += 1
    try:
        await socket.accept()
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
