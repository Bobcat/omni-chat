"""Authenticated, bounded messages over the local Sandbox Pool socket."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
import stat
import struct


_FRAME = struct.Struct("!I")
_PEER = struct.Struct("=iII")


class SandboxIdentityError(PermissionError):
    pass


class IncompleteReply(ValueError):
    pass


def socket_exists(path: Path, uid: int) -> bool:
    try:
        directory = path.parent.lstat()
        info = path.lstat()
    except OSError:
        return False
    return (stat.S_ISDIR(directory.st_mode) and directory.st_uid == uid
            and stat.S_ISSOCK(info.st_mode) and info.st_uid == uid)


@asynccontextmanager
async def connect(path: Path, uid: int):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.setblocking(False)
        await asyncio.get_running_loop().sock_connect(peer, str(path))
        _, peer_uid, _ = _PEER.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size))
        if peer_uid != uid:
            raise SandboxIdentityError("Sandbox Pool identity could not be verified")
        yield peer


async def read_exact(sock: socket.socket, count: int) -> bytes:
    loop = asyncio.get_running_loop()
    result = bytearray()
    while len(result) < count:
        part = await loop.sock_recv(sock, min(count - len(result), 65536))
        if not part:
            raise IncompleteReply("Incomplete sandbox reply")
        result.extend(part)
    return bytes(result)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate sandbox reply fields")
    return result


async def send(peer: socket.socket, request: dict) -> None:
    body = json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    await asyncio.get_running_loop().sock_sendall(peer, _FRAME.pack(len(body)) + body)


async def receive(peer: socket.socket, *, max_bytes: int):
    size, = _FRAME.unpack(await read_exact(peer, _FRAME.size))
    if not 0 < size <= max_bytes:
        raise ValueError("Invalid sandbox reply size")
    return json.loads((await read_exact(peer, size)).decode("utf-8"), object_pairs_hook=_unique_fields)
