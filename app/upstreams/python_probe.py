"""Client for the disposable, fixed-script gVisor probe only."""

import asyncio
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import stat
import struct
import time

from app.tools.contract import ToolError


_LAB_SOCKET = re.compile(r"/tmp/omnichat-python-socket\.[A-Za-z0-9]{6}/wire/fixture\.sock")
_FRAME = struct.Struct("!I")
_PEER = struct.Struct("=iII")
_MAX_REPLY_BYTES = 1024
_TIMEOUT_S = 14.0


async def _read_exact(sock: socket.socket, count: int) -> bytes:
    loop = asyncio.get_running_loop()
    result = bytearray()
    while len(result) < count:
        part = await loop.sock_recv(sock, count - len(result))
        if not part:
            raise ValueError("Incomplete probe reply")
        result.extend(part)
    return bytes(result)


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate probe reply fields")
    return result


class PythonProbeRunner:
    def __init__(self, path: Path, runner_uid: int):
        self.path = path
        self.runner_uid = runner_uid
        self.used = False

    @classmethod
    def configured(cls, path: str) -> "PythonProbeRunner | None":
        if not _LAB_SOCKET.fullmatch(path) or os.geteuid() == 0:
            return None
        try:
            uid = pwd.getpwnam("omnichat-runner").pw_uid
        except KeyError:
            return None
        if not 0 < uid != os.geteuid():
            return None
        return cls(Path(path), uid)

    @property
    def available(self) -> bool:
        if self.used:
            return False
        try:
            for directory in (self.path.parent.parent, self.path.parent):
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                    return False
            info = self.path.lstat()
        except OSError:
            return False
        return stat.S_ISSOCK(info.st_mode) and info.st_uid == self.runner_uid

    async def run(self, deadline: float) -> str:
        loop = asyncio.get_running_loop()
        limit = min(deadline, loop.time() + _TIMEOUT_S)
        if not self.available or limit <= loop.time():
            raise ToolError("The fixed Python probe is not available.")
        # Claim before the first await. All chats share this one-shot runner.
        self.used = True
        try:
            async with asyncio.timeout_at(limit):
                # Exiting this scope closes the socket on cancellation too.
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                    peer.setblocking(False)
                    await loop.sock_connect(peer, str(self.path))
                    _, uid, _ = _PEER.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size))
                    if uid != self.runner_uid:
                        raise ToolError("The fixed Python probe runner identity could not be verified.")
                    remaining = limit - loop.time()
                    if remaining <= 0:
                        raise TimeoutError
                    run_id = secrets.token_hex(16)
                    request = json.dumps({
                        "op": "run", "profile": "python-fixture", "run_id": run_id,
                        "admit_before_ns": time.monotonic_ns() + int(min(3.0, remaining) * 1_000_000_000),
                    }).encode()
                    await loop.sock_sendall(peer, _FRAME.pack(len(request)) + request)
                    size, = _FRAME.unpack(await _read_exact(peer, _FRAME.size))
                    if not 0 < size <= _MAX_REPLY_BYTES:
                        raise ValueError("Invalid probe reply size")
                    result = json.loads(await _read_exact(peer, size), object_pairs_hook=_unique_fields)
                    if result != {"run_id": run_id, "status": "ok", "stdout": "385"}:
                        raise ValueError("Unexpected probe reply")
                    return result["stdout"]
        except TimeoutError:
            raise ToolError("The fixed Python probe timed out.") from None
        except (OSError, ValueError, RecursionError):
            raise ToolError("The fixed Python probe did not return a valid result.") from None
