"""Client for the authenticated local Sandbox Pool socket."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import pwd
import re
import secrets
from typing import BinaryIO, Self

from app.config import LIMITS

from . import ipc


_SOCKET = Path("/run/sandbox-pool/pool.sock")
_MAX_TIMEOUT_MS = 300_000
_STORAGE = "volatile-v1"
MAX_CODE_BYTES = LIMITS.code_bytes
MAX_CSV_BYTES = LIMITS.csv_upload_bytes
MAX_AUDIO_BYTES = LIMITS.mp3_upload_bytes
MAX_AUDIO_MS = LIMITS.mp3_duration_ms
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
    "input_capacity": "There is not enough space to stage this input.",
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
    "invalid_output": "{name} returned invalid output.",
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


def valid_code(code: str) -> bool:
    try:
        return bool(code.strip()) and "\0" not in code and len(code.encode("utf-8")) <= MAX_CODE_BYTES
    except UnicodeError:
        return False


def valid_runner_text(value: str) -> bool:
    return all(char.isprintable() or char in "\n\r\t" for char in value)


def _valid_text(value: object, max_bytes: int) -> bool:
    return isinstance(value, str) and valid_runner_text(value) and len(value.encode("utf-8")) <= max_bytes


def _program_result(record: dict) -> ProgramResult:
    if (record.keys() != _CODE_RESULT_FIELDS
            or not _valid_text(record["stdout"], MAX_STDOUT_BYTES)
            or not _valid_text(record["stderr"], MAX_STDERR_BYTES)
            or type(record["stdout_truncated"]) is not bool
            or type(record["stderr_truncated"]) is not bool):
        raise ValueError("Invalid program result")
    status = record.pop("status")
    code, stop = record["exit_code"], record["stop_reason"]
    if status == "exited" and type(code) is int and 0 <= code <= 255 and stop is None:
        return ProgramResult(**record)
    if status == "stopped" and code is None and stop in ("deadline", "output_limit", "cancelled"):
        return ProgramResult(**record)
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
        csv_input: tuple[BinaryIO, int] | None = None, on_admitted: Callable[[], None] | None = None,
    ) -> ProgramResult:
        if profile not in ("python", "bash"):
            raise ValueError("Expected a code profile")
        name = "Python" if profile == "python" else "Bash"
        if not isinstance(code, str) or not valid_code(code):
            raise SandboxError(f"Invalid {name} code for this profile.")
        if csv_input is not None and not 0 < csv_input[1] <= MAX_CSV_BYTES:
            raise SandboxError("The selected CSV has an invalid size.")
        result = await self._exchange(deadline, fairness_key, profile, name, program=code,
                                      attachment=csv_input, on_admitted=on_admitted)
        try:
            return _program_result(result)
        except ValueError:
            raise SandboxError(f"Sandbox Pool did not return a valid {name} result.") from None

    async def inspect_csv(self, deadline: float, source: BinaryIO, size: int, *, fairness_key: str) -> dict | None:
        if not 0 < size <= MAX_CSV_BYTES:
            raise ValueError("Invalid CSV input size")
        result = await self._exchange(deadline, fairness_key, "csv", "CSV inspection", attachment=(source, size))
        if result == {"status": "invalid_csv"}:
            return None
        if (result.keys() == {"status", "rows", "columns"} and result["status"] == "ok"
                and type(result["rows"]) is int and 1 <= result["rows"] <= 10_000
                and type(result["columns"]) is int and 1 <= result["columns"] <= 128):
            return {"records": result["rows"], "columns": result["columns"]}
        raise SandboxError("Sandbox Pool did not return a valid CSV inspection result.")

    async def inspect_mp3(self, deadline: float, source: BinaryIO, size: int, *, fairness_key: str) -> int:
        if not 0 < size <= MAX_AUDIO_BYTES:
            raise ValueError("The attachment is not a readable MP3 file.")
        result = await self._exchange(deadline, fairness_key, "mp3", "MP3 inspection", attachment=(source, size))
        if result == {"status": "invalid_mp3"}:
            raise ValueError("The attachment is not a readable MP3 file.")
        if result == {"status": "too_long"} or (result.get("status") == "ok" and type(result.get("duration_ms")) is int
                                                and result["duration_ms"] > MAX_AUDIO_MS):
            raise ValueError(f"MP3 recordings can be up to {MAX_AUDIO_MS / 3600000:g} hours long.")
        if (result.keys() == {"status", "duration_ms"} and result["status"] == "ok"
                and type(result["duration_ms"]) is int and 0 < result["duration_ms"] <= MAX_AUDIO_MS):
            return result["duration_ms"]
        raise SandboxError("Sandbox Pool did not return a valid MP3 inspection result.")

    async def _exchange(
        self, deadline: float, fairness_key: str, profile: str, name: str, *,
        program: str | None = None, attachment: tuple[BinaryIO, int] | None = None,
        on_admitted: Callable[[], None] | None = None,
    ) -> dict:
        if not self.available:
            raise SandboxError("Sandbox Pool is unavailable. Try again.", reason="unavailable")
        if not _FAIRNESS_KEY.fullmatch(fairness_key):
            raise ValueError("Invalid sandbox fairness key")
        loop = asyncio.get_running_loop()
        run_id = secrets.token_hex(16)
        admitted = False
        source_bytes = program.encode("utf-8") if program is not None else b""
        header = {"run_id": run_id, "profile": profile, "access": "local", "fairness_key": fairness_key,
                  "storage": _STORAGE, "program_size": len(source_bytes),
                  "input_size": attachment[1] if attachment is not None else 0}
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
                if source_bytes:
                    await loop.sock_sendall(peer, source_bytes)
                if attachment is not None:
                    source, remaining = attachment
                    while remaining:
                        chunk = source.read(min(remaining, 64 * 1024))
                        if not chunk or len(chunk) > remaining:
                            raise ValueError("Incomplete sandbox input")
                        try:
                            await loop.sock_sendall(peer, chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break  # A typed refusal can already be waiting in the reply pipe.
                        remaining -= len(chunk)
                result = await self._receive(peer, run_id)
                _raise_failure(result, name)
                if not isinstance(result.get("status"), str):
                    raise ValueError("Invalid sandbox result status")
                return result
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
