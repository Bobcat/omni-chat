"""Start OmniChat, register API routes and serve the browser app."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import fcntl
from hashlib import blake2s
import logging
import os
from pathlib import Path
import sqlite3
import stat
from uuid import UUID

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import grpc
import httpx
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Scope

from app.agent.temporary import TemporaryChats
from app.agent.tools.web_search import WebSearch
from app.api import access, chats, files, models, pairing, preview, replies, temporary, voice
from app.chats.store import ChatStore
from app.config import (
    LIMITS, TemporaryChatOptions, VoiceSettings, load_deepseek_key, load_public_origin, load_settings,
)
from app.upstreams.asr.pool import ASRPool
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.sandbox.image import decoder_ready
from app.upstreams.tts.client import TTSPool
from app.upstreams.web_fetch.client import FetchClient

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
CHAT_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    # KaTeX uses style attributes for glyph positioning and spacing.
    "style-src-attr 'unsafe-inline'; img-src 'self'; font-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
logger = logging.getLogger(__name__)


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
    app.state.pairing = pairing.Pairing() if app.state.public_origin and settings.get("browser_pairing") is True else None
    app.state.html_preview = settings.get("html_preview") is True
    app.state.web_fetch = FetchClient() if settings.get("web_fetch") is True else None
    app.state.new_chat_models = settings["llm_pool"]["new_chat_models"]
    locked_model = settings["llm_pool"]["locked_model"]
    temporary_options = TemporaryChatOptions.model_validate(settings["temporary_chat"])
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
            temporary_models=temporary_options.verified_models,
            remote_chat_models=settings["llm_pool"]["remote_chat_models"],
            reasoning_defaults=settings["llm_pool"]["reasoning_defaults"],
            use_recommended_decoding=settings["llm_pool"]["use_recommended_decoding"],
        )
        app.state.model_switch = models.ModelSwitch(app.state.llm_pool, locked_model) if locked_model else None
        app.state.asr_pool = ASRPool(asr_client, float(asr_settings["timeout_s"]))
        app.state.voice_settings = VoiceSettings(settings["live"])
        app.state.tts_pool = None
        if tts_settings["target"]:
            channel = await stack.enter_async_context(grpc.aio.insecure_channel(tts_settings["target"]))
            app.state.tts_pool = TTSPool(channel, tts_settings)
        app.state.web_search = None
        app.state.sandbox_pool = SandboxPool.configured() if os.environ.get("OMNICHAT_BASH_PYTHON") == "1" else None
        app.state.view_image = (settings.get("view_image") is True and client.base_url.host in {"127.0.0.1", "::1"}
                                and await decoder_ready(app.state.sandbox_pool))
        if settings.get("view_image") is True and not app.state.view_image:
            logger.warning("view_image disabled. Check the local LLM Pool endpoint and Sandbox Pool image decoder.")
        app.state.public_files = (os.environ.get("OMNICHAT_PUBLIC_FILES") == "1"
                                  and client.base_url.host in {"127.0.0.1", "::1"})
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
        if temporary_options.enabled and client.base_url.host not in {"127.0.0.1", "::1"}:
            logger.error("Temporary Chat requires a loopback LLM Pool endpoint.")
        elif temporary_options.enabled:
            app.state.temporary = TemporaryChats(temporary_options)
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
app.router.routes.insert(0, preview.site)
app.mount("/assets/{revision}", ChatAssets(directory=STATIC_DIR), name="static")
app.include_router(models.router)
app.include_router(pairing.router)
app.include_router(chats.router)
app.include_router(replies.router)
app.include_router(files.router)
app.include_router(temporary.router)
app.include_router(voice.router)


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
    policy = CHAT_CONTENT_SECURITY_POLICY
    if access.files_enabled(request):
        html = html.replace('data-files="0"', 'data-files="1"')
        if preview.enabled(request) and access.is_direct_local_request(request):
            html = html.replace('data-files="1"', f'data-files="1" data-preview="{preview.ORIGIN}"')
            policy += f"; frame-src {preview.ORIGIN}"
    days = LIMITS.guest_days
    seconds = LIMITS.temporary_idle_s
    amount, unit = (seconds, "second") if seconds % 60 else (seconds // 60, "minute")
    return HTMLResponse(
        html.replace("{{MESSAGE_CHARS}}", str(replies.MAX_MESSAGE_CHARS))
        .replace("{{CHAT_TITLE_CHARS}}", str(LIMITS.chat_title_chars))
        .replace("{{INSTANCE_ID}}", replies.INSTANCE_ID)
        .replace("{{GUEST_RETENTION}}", f"{days} day{'s' if days != 1 else ''}")
        .replace("{{TEMPORARY_IDLE}}", f"{amount} {unit}{'s' if amount != 1 else ''}")
        .replace("/static/", f"/assets/{revision.hexdigest()}/"),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": policy,
        },
    )


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
    response = await http_exception_handler(request, exc)
    if (request.url.path.startswith("/api/temporary/")
            or request.scope.get("endpoint") in (
                files.list_files, files.download_input, files.download_output, chats.get_turn, chats.delete_last_turn,
            )):
        response.headers["Cache-Control"] = "no-store"
    return response
