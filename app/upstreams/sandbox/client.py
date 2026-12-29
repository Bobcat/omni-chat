"""Client for the authenticated local Sandbox Pool socket."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import os
from pathlib import Path
import pwd
import re
import secrets
from typing import Self

from app.config import LIMITS

from . import ipc
from .files import Entry, MAX_WIRE, read_output, request_parts


_SOCKET = Path("/run/sandbox-pool/pool.sock")
_MAX_TIMEOUT_MS = 300_000
_STORAGE = "volatile-v2"
MAX_CHAT_BYTES = 8 << 20
MAX_CODE_BYTES = LIMITS.code_bytes
MAX_STDOUT_BYTES = 16 * 1024
MAX_STDERR_BYTES = 4 * 1024
_MAX_REPLY_BYTES = 6 * (MAX_STDOUT_BYTES + MAX_STDERR_BYTES) + 2048
_CODE_RESULT_FIELDS = {"status", "exit_code", "stdout", "stderr", "stdout_truncated", "stderr_truncated", "stop_reason"}
_FAIRNESS_KEY = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_REFUSALS = {
    "queue_full": "The sandbox queue is full. Try again after another job finishes.",
    "queue_timeout": "The sandbox was busy for too long. Try again.",
    "expired": "{name} did not start before its deadline.",
    "restart": "Sandbox Pool restarted. Try again.",
    "input_capacity": "There is not enough space for this sandbox call.",
    "duplicate": "{name} could not start because its job ID was already in use.",
    "invalid": "{name} could not start because Sandbox Pool rejected the request.",
}
_FAILURES = {
    "restart": _REFUSALS["restart"],
    "runtime_failed": "The isolated {name} runtime could not complete its setup.",
    "killed": "The isolated {name} runtime stopped unexpectedly.",
    "memory_limit": "{name} exceeded its sandbox memory limit.",
    "deadline": "{name} timed out.",
    "output_limit": "{name} exceeded its output limit.",
}


class SandboxError(RuntimeError):
    def __init__(self, message: str, *, reason: str | None = None):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ProgramResult:
    stdout: str
    stderr: str = ""
    exit_code: int | None = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stop_reason: str | None = None
    output: tuple[Entry, ...] | None = field(default=None, repr=False)
    files_error: str | None = None


def encode_program(code: object) -> bytes | None:
    if not isinstance(code, str) or not code.strip() or "\0" in code:
        return None
    try:
        return code.encode("utf-8")
    except UnicodeError:
        return None


def valid_runner_text(value: str) -> bool:
    return all(char.isprintable() or char in "\n\r\t" for char in value)


def _valid_text(value: object, max_bytes: int) -> bool:
    return isinstance(value, str) and valid_runner_text(value) and len(value.encode("utf-8")) <= max_bytes


async def _program_result(peer, record: dict, files: tuple[Entry, ...]) -> ProgramResult:
    size = error = None
    if record.get("status") == "exited":
        if "files_error" in record:
            error = record.pop("files_error")
        else:
            size = record.pop("files_size", None)
    if (record.keys() != _CODE_RESULT_FIELDS
            or not _valid_text(record["stdout"], MAX_STDOUT_BYTES)
            or not _valid_text(record["stderr"], MAX_STDERR_BYTES)
            or type(record["stdout_truncated"]) is not bool
            or type(record["stderr_truncated"]) is not bool):
        raise ValueError("Invalid program result")
    status = record.pop("status")
    code, stop = record["exit_code"], record["stop_reason"]
    if status == "exited" and type(code) is int and 0 <= code <= 255 and stop is None:
        if error in ("invalid_tree", "quota", "unreadable"):
            return ProgramResult(**record, output=None, files_error=error)
        if type(size) is not int or not 0 <= size <= MAX_WIRE:
            raise ValueError("Invalid sandbox output size")
        output = await read_output(lambda count: ipc.read_exact(peer, count), size, files)
        return ProgramResult(**record, output=output)
    if status == "stopped" and code is None and stop in ("deadline", "output_limit", "cancelled"):
        return ProgramResult(**record, output=None, files_error=stop)
    raise ValueError("Invalid program exit status")


def _raise_failure(result: dict, name: str) -> None:
    if result.keys() != {"status", "reason"}:
        return
    status, reason = result["status"], result["reason"]
    if not isinstance(status, str) or not isinstance(reason, str):
        raise ValueError("Invalid sandbox failure")
    messages = {"not_admitted": _REFUSALS, "failed": _FAILURES}.get(status, {})
    if reason in messages:
        raise SandboxError(messages[reason].format(name=name), reason=reason)


class SandboxPool:
    _local_bash_profile = "bash"

    def __init__(self, path: Path, service_uid: int):
        self.path = path
        self.service_uid = service_uid

    @classmethod
    def configured(cls) -> Self | None:
        try:
            uid = pwd.getpwnam("sandbox-pool").pw_uid
        except KeyError:
            return None
        if len({0, uid, os.geteuid()}) != 3:
            return None
        return cls(_SOCKET, uid)

    @property
    def available(self) -> bool:
        return ipc.socket_exists(self.path, self.service_uid)

    async def run(
        self, deadline: float, *, fairness_key: str, code: str, profile: str = "python",
        files: tuple[Entry, ...] = (), public: bool = False, chat_json: bytes | None = None,
        on_admitted: Callable[[], None] | None = None,
    ) -> ProgramResult:
        if profile not in ("python", "bash"):
            raise ValueError("Expected a code profile")
        name = "Python" if profile == "python" else "Bash"
        if profile == "bash" and not public:
            profile = self._local_bash_profile
        source_bytes = encode_program(code)
        if source_bytes is None or len(source_bytes) > MAX_CODE_BYTES:
            raise SandboxError(f"Invalid {name} code for this profile.")
        if chat_json is not None and (not isinstance(chat_json, bytes) or not 0 < len(chat_json) <= MAX_CHAT_BYTES):
            raise ValueError("Invalid chat snapshot")
        if not self.available:
            raise SandboxError("Sandbox Pool is unavailable. Try again.", reason="unavailable")
        if not _FAIRNESS_KEY.fullmatch(fairness_key):
            raise ValueError("Invalid sandbox fairness key")
        loop = asyncio.get_running_loop()
        run_id = secrets.token_hex(16)
        admitted = False
        parts = request_parts(files)
        header = {"run_id": run_id, "profile": profile, "access": "public" if public else "local",
                  "fairness_key": fairness_key, "chat_size": len(chat_json) if chat_json else 0,
                  "storage": _STORAGE, "program_size": len(source_bytes), "files_size": sum(map(len, parts))}
        try:
            async with asyncio.timeout_at(deadline), ipc.connect(self.path, self.service_uid) as peer:
                header["timeout_ms"] = min(_MAX_TIMEOUT_MS, max(0, int((deadline - loop.time()) * 1000)))
                await ipc.send(peer, header)
                result = await self._receive(peer, run_id)
                _raise_failure(result, name)
                if result != {"status": "admitted", "storage": _STORAGE}:
                    raise ValueError("Expected sandbox admission")
                admitted = True
                if on_admitted is not None:
                    on_admitted()
                await loop.sock_sendall(peer, source_bytes)
                for part in parts:
                    await loop.sock_sendall(peer, part)
                if chat_json:
                    await loop.sock_sendall(peer, chat_json)
                result = await self._receive(peer, run_id)
                _raise_failure(result, name)
                return await _program_result(peer, result, files)
        except TimeoutError:
            message = _FAILURES["deadline"] if admitted else _REFUSALS["expired"]
            raise SandboxError(message.format(name=name), reason="deadline" if admitted else "expired") from None
        except ipc.SandboxIdentityError:
            raise SandboxError("Sandbox Pool identity could not be verified.", reason="identity") from None
        except (ConnectionError, FileNotFoundError, ipc.IncompleteReply):
            message = "Sandbox Pool disconnected." if admitted else "Sandbox Pool is unavailable."
            raise SandboxError(f"{message} Try again.", reason="disconnect") from None
        except (OSError, ValueError, RecursionError):
            raise SandboxError(f"Sandbox Pool did not return a valid {name} result.") from None

    @staticmethod
    async def _receive(peer, run_id: str) -> dict:
        result = await ipc.receive(peer, max_bytes=_MAX_REPLY_BYTES)
        if not isinstance(result, dict) or result.pop("run_id", None) != run_id:
            raise ValueError("Unexpected sandbox result ID")
        return result
