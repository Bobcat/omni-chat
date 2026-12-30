"""List and transfer chat files and manage download resources."""

import asyncio
from contextlib import AsyncExitStack
import os
from time import time
from typing import BinaryIO
from urllib.parse import quote, unquote_to_bytes
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from app.api.access import (
    files_enabled, public_request, renew_guest, require_chat, require_same_origin, same_origin,
)
from app.chats.files import ChatFiles, InvalidUploadName, TemporaryFiles, UploadLimit
from app.config import LIMITS

router = APIRouter()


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


def valid_file_url(request: Request) -> bool:
    # Require exactly one lossless decode and literal separators between components.
    raw = request.scope.get("raw_path")
    return bool(raw and b"%2f" not in raw.lower() and unquote_to_bytes(raw) == request.scope["path"].encode())


@router.put("/api/conversations/{conversation_id}/input/{name}")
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
        result["file_changes"] = {"at": time(), "paths": {"input/" + result["name"]: "updated"}}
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


@router.get("/api/conversations/{conversation_id}/files")
async def list_files(conversation_id: UUID, request: Request) -> Response:
    _, files = saved_files(request, conversation_id)
    try:
        listing = await files.list_files()
    except PermissionError:
        raise HTTPException(404, "Chat not found.") from None
    except (OSError, ValueError):
        raise HTTPException(503, "Could not list chat files.") from None
    return JSONResponse(listing, headers={"Cache-Control": "no-store"})


@router.get("/api/conversations/{conversation_id}/input/{name}")
async def download_input(conversation_id: UUID, name: str, request: Request) -> StreamingResponse:
    return await download_file(request, conversation_id, "input", name)


@router.get("/api/conversations/{conversation_id}/output/{path:path}")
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
                opened = time()
            except (OSError, ValueError):
                raise HTTPException(404, "File not found.") from None
        response = DownloadResponse(source, path.rsplit("/", 1)[-1], resources)
        response.headers["X-File-Snapshot"] = str(opened)
        renew_guest(request, response, owner)
        return response
    except BaseException:
        await resources.aclose()
        raise
