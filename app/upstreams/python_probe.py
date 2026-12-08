"""Client for the fixed, offline gVisor launcher and its status service."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import pwd
import secrets
import socket
import stat
import struct
import time

from app.tools.contract import ToolError


_RUN_SOCKET = Path("/run/omnichat-launcher/run.sock")
_STATUS_SOCKET = Path("/run/omnichat-probe-status/control.sock")
_FRAME = struct.Struct("!I")
_PEER = struct.Struct("=iII")
_MAX_REPLY_BYTES = 1024
_TIMEOUT_S = 14.0
_REFUSALS = {
    "expired": "The fixed Python probe did not start before its admission deadline.",
    "receipt_limit": "The fixed Python probe did not start because its receipt limit was reached.",
}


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
    def __init__(self, path: Path, runner_uid: int, status_path: Path, status_uid: int):
        self.path = path
        self.runner_uid = runner_uid
        self.status_path = status_path
        self.status_uid = status_uid
        self.pending: str | None = None
        self._running = False

    @classmethod
    def configured(cls, enabled: str) -> "PythonProbeRunner | None":
        uid = os.geteuid()
        if enabled != "1" or uid == 0:
            return None
        try:
            runner_uid = pwd.getpwnam("omnichat-runner").pw_uid
            status_uid = pwd.getpwnam("omnichat-status").pw_uid
        except KeyError:
            return None
        if len({0, uid, runner_uid, status_uid}) != 4:
            return None
        return cls(_RUN_SOCKET, runner_uid, _STATUS_SOCKET, status_uid)

    @staticmethod
    def _socket_exists(path: Path, uid: int) -> bool:
        try:
            directory = path.parent.lstat()
            info = path.lstat()
        except OSError:
            return False
        return (stat.S_ISDIR(directory.st_mode) and directory.st_uid == uid
                and stat.S_ISSOCK(info.st_mode) and info.st_uid == uid)

    @property
    def available(self) -> bool:
        return (self.pending is None and self._socket_exists(self.path, self.runner_uid)
                and self._socket_exists(self.status_path, self.status_uid))

    @staticmethod
    @asynccontextmanager
    async def _connect(path: Path, uid: int):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.setblocking(False)
            await asyncio.get_running_loop().sock_connect(peer, str(path))
            _, peer_uid, _ = _PEER.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size))
            if peer_uid != uid:
                raise ToolError("The fixed Python probe runner identity could not be verified.")
            yield peer

    @staticmethod
    async def _exchange(peer: socket.socket, request: dict):
        body = json.dumps(request).encode()
        await asyncio.get_running_loop().sock_sendall(peer, _FRAME.pack(len(body)) + body)
        size, = _FRAME.unpack(await _read_exact(peer, _FRAME.size))
        if not 0 < size <= _MAX_REPLY_BYTES:
            raise ValueError("Invalid probe reply size")
        return json.loads(await _read_exact(peer, size), object_pairs_hook=_unique_fields)

    async def refresh(self) -> None:
        run_id = self.pending
        if run_id is None or self._running or not self._socket_exists(self.status_path, self.status_uid):
            return
        try:
            async with asyncio.timeout(0.5), self._connect(self.status_path, self.status_uid) as peer:
                result = await self._exchange(peer, {"op": "status", "run_id": run_id})
        except (ToolError, TimeoutError, OSError, ValueError, RecursionError):
            return
        if self.pending == run_id and result == {"run_id": run_id, "status": "settled"}:
            self.pending = None

    async def run(self, deadline: float) -> str:
        loop = asyncio.get_running_loop()
        limit = min(deadline, loop.time() + _TIMEOUT_S)
        if not self.available or limit <= loop.time():
            raise ToolError("The fixed Python probe is not available.")
        # Claim before the first await. All chats share one launcher slot.
        run_id = secrets.token_hex(16)
        self.pending = run_id
        self._running = True
        dispatched = definitive = False
        try:
            async with asyncio.timeout_at(limit), self._connect(self.path, self.runner_uid) as peer:
                remaining = limit - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                dispatched = True
                result = await self._exchange(peer, {
                    "op": "run", "profile": "python-fixture", "run_id": run_id,
                    "admit_before_ns": time.monotonic_ns() + int(min(3.0, remaining) * 1_000_000_000),
                })
                for reason, message in _REFUSALS.items():
                    if result == {"run_id": run_id, "status": "not_admitted", "reason": reason}:
                        definitive = True
                        raise ToolError(message)
                if result != {"run_id": run_id, "status": "ok", "stdout": "385"}:
                    raise ValueError("Unexpected probe reply")
                definitive = True
                return result["stdout"]
        except TimeoutError:
            raise ToolError("The fixed Python probe timed out.") from None
        except (OSError, ValueError, RecursionError):
            raise ToolError("The fixed Python probe did not return a valid result.") from None
        finally:
            if definitive or not dispatched:
                self.pending = None
            self._running = False
