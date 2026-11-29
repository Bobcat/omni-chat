from contextlib import aclosing, asynccontextmanager
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.types import Receive, Scope, Send

from app.conversation import Conversation
from app.upstreams.llm_pool import LLMPool

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"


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
    async with httpx.AsyncClient(
        base_url=pool_url, timeout=httpx.Timeout(120.0, connect=5.0)
    ) as client:
        app.state.llm_pool = LLMPool(client, model)
        app.state.conversations = {}
        yield


app = FastAPI(title="OmniChat", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
async def home() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/api/conversations", status_code=201)
async def create_conversation(request: Request) -> dict[str, UUID]:
    conversation_id = uuid4()
    request.app.state.conversations[conversation_id] = Conversation()
    return {"id": conversation_id}


@app.post("/api/conversations/{conversation_id}/messages")
async def send_message(
    conversation_id: UUID, message: MessageRequest, request: Request
) -> StreamingResponse:
    conversation = request.app.state.conversations.get(conversation_id)
    if conversation is None:
        raise HTTPException(404, "This conversation has ended. Open a new chat.")
    text = message.text.strip()
    if not text:
        raise HTTPException(422, "Enter a message.")

    async def lines():
        async with aclosing(conversation.reply(request.app.state.llm_pool, text)) as events:
            async for event in events:
                yield json.dumps(event, ensure_ascii=False) + "\n"

    return ReplyResponse(
        lines(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store, no-transform"},
    )
