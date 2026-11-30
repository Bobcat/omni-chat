from contextlib import AsyncExitStack, aclosing, asynccontextmanager
import logging
import json
import os
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

import grpc
import httpx
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.types import Receive, Scope, Send

from app.config import VoiceSettings, load_deepseek_key, load_settings
from app.conversation.controller import Conversation
from app.conversation.live_voice import VoiceSession
from app.tools.web_search import WebSearch
from app.upstreams.asr_pool import ASRPool, ASRPoolError
from app.upstreams.llm_pool import LLMPool
from app.upstreams.tts_pool import TTSPool

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
CONVERSATION_IDLE_S = 24 * 60 * 60
MAX_MESSAGE_CHARS = 16_000
logger = logging.getLogger(__name__)


class MessageRequest(BaseModel):
    text: str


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
        yield


app = FastAPI(title="OmniChat", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
async def home() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/api/conversations", status_code=201)
async def create_conversation(request: Request) -> dict[str, UUID]:
    state = request.app.state
    cutoff = monotonic() - CONVERSATION_IDLE_S
    for conversation_id, conversation in list(state.conversations.items()):
        if conversation.idle_before(cutoff):
            del state.conversations[conversation_id]
    conversation_id = uuid4()
    state.conversations[conversation_id] = Conversation(web_search=state.web_search)
    return {"id": conversation_id}


@app.post("/api/conversations/{conversation_id}/messages")
async def send_message(
    conversation_id: UUID, message: MessageRequest, request: Request
) -> StreamingResponse:
    conversation = request.app.state.conversations.get(conversation_id)
    if conversation is None:
        raise HTTPException(404, "This conversation has ended. Reload the page to start a new chat.")
    if len(message.text) > MAX_MESSAGE_CHARS:
        raise HTTPException(422, f"Messages can contain up to {MAX_MESSAGE_CHARS:,} characters.")
    text = message.text.strip()
    if not text:
        raise HTTPException(422, "Enter a message.")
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
    conversation = state.conversations.get(conversation_id)
    if conversation is None:
        await socket.close(code=1008)
        return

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
