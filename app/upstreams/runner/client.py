"""App clients for the local sandbox launcher."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
import os
from pathlib import Path
import pwd
import secrets
import stat
import time
from typing import BinaryIO, Self

from . import ipc


_PYTHON_SOCKET = Path("/run/omnichat-launcher/python.sock")
_PYTHON_TIMEOUT_S = 14.0
MAX_CODE_BYTES = 4096
MAX_STDOUT_BYTES = 16 * 1024
MAX_DIAGNOSTIC_BYTES = 512
_MAX_PYTHON_REPLY = 6 * MAX_STDOUT_BYTES + 1024
MAX_AUDIO_BYTES = 128 * 1024 * 1024
MAX_AUDIO_MS = 2 * 60 * 60 * 1000
_CSV_LABEL = "CSV inspection"
_MP3_ADMISSION_S = 10
_MP3_TIMEOUT_S = 30
_REFUSALS = {
    "expired": "{name} did not start before its admission deadline.",
    "receipt_limit": "{name} did not start because its receipt limit was reached.",
}
_FAILURES = {
    "failed": "{name} did not complete successfully.",
    "runtime_failed": "The isolated {name} runtime could not complete its setup.",
    "deadline": "{name} timed out.",
    "output_limit": "{name} exceeded its output limit.",
    "invalid_output": "{name} returned invalid text.",
}


class RunnerError(RuntimeError):
    def __init__(self, message: str, *, diagnostic: str | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic


@dataclass(frozen=True)
class PythonPreview:
    stdout: str
    stopped: bool


def valid_code(code: str) -> bool:
    try:
        return bool(code.strip()) and "\0" not in code and len(code.encode("utf-8")) <= MAX_CODE_BYTES
    except UnicodeError:
        return False


def valid_runner_text(value: str) -> bool:
    return all(char.isprintable() or char in "\n\r\t" for char in value)


def _valid_stdout(stdout) -> bool:
    return (isinstance(stdout, str) and valid_runner_text(stdout)
            and len(stdout.encode("utf-8")) <= MAX_STDOUT_BYTES)


def _python_reply(run_id: str, result: object, *, name: str = "Python") -> str | PythonPreview:
    for reason, message in _FAILURES.items():
        failure = {"run_id": run_id, "status": "failed", "reason": reason}
        if result == failure:
            raise RunnerError(message.format(name=name))
        if reason == "failed" and isinstance(result, dict) and "diagnostic" in result:
            detail = result["diagnostic"]
            if (isinstance(detail, str) and detail.isprintable()
                    and len(detail.encode("utf-8")) <= MAX_DIAGNOSTIC_BYTES
                    and result == {**failure, "diagnostic": detail}):
                raise RunnerError(message.format(name=name), diagnostic=detail if name == "Python" else None)
    if not isinstance(result, dict) or result.get("run_id") != run_id or not _valid_stdout(result.get("stdout")):
        raise ValueError("Unexpected Python reply")
    if result.keys() == {"run_id", "status", "stdout"} and result["status"] == "ok":
        return result["stdout"]
    if (result.keys() == {"run_id", "status", "stdout", "stopped"}
            and result["status"] == "partial" and type(result["stopped"]) is bool):
        return PythonPreview(result["stdout"], result["stopped"])
    raise ValueError("Unexpected Python reply")


class PythonRunnerClient:
    def __init__(self, path: Path, runner_uid: int):
        self.path = path
        self.runner_uid = runner_uid
        self._slot = asyncio.Lock()
        self.active_run_id: str | None = None

    @classmethod
    def configured(cls, enabled: str) -> Self | None:
        uid = os.geteuid()
        if enabled != "1" or uid == 0:
            return None
        try:
            runner_uid = pwd.getpwnam("omnichat-runner").pw_uid
        except KeyError:
            return None
        if len({0, uid, runner_uid}) != 3:
            return None
        return cls(_PYTHON_SOCKET, runner_uid)

    @property
    def available(self) -> bool:
        return ipc.socket_exists(self.path, self.runner_uid)

    async def run(self, deadline: float, *, code: str, csv_input: tuple[BinaryIO, int] | None = None,
                  name: str = "Python") -> str | PythonPreview:
        if not isinstance(code, str) or not valid_code(code):
            raise RunnerError(f"Invalid {name} code for this runner profile.")
        workload: dict[str, str | int] = {"profile": "python-text", "code": code}
        source = None
        if csv_input is not None:
            source, size = csv_input
            workload.update(profile="python-csv", size=size)
        return await self._exchange(deadline, workload, source=source,
                                    max_reply_bytes=_MAX_PYTHON_REPLY,
                                    parse_reply=partial(_python_reply, name=name), name=name)

    async def inspect_csv(self, deadline: float, source: BinaryIO, size: int) -> str:
        result = await self._exchange(deadline, {"profile": "csv-inspection", "size": size},
                                      max_reply_bytes=1024, parse_reply=partial(_python_reply, name=_CSV_LABEL),
                                      source=source, name=_CSV_LABEL)
        if isinstance(result, PythonPreview):
            raise RunnerError("CSV inspection did not return a complete result.")
        return result

    async def _exchange(self, deadline: float, workload: dict, *, max_reply_bytes: int,
                        parse_reply: Callable[[str, object], str | PythonPreview], source: BinaryIO | None = None,
                        name: str = "Python") -> str | PythonPreview:
        loop = asyncio.get_running_loop()
        admission_error = _REFUSALS["expired"].format(name=name)
        try:
            async with asyncio.timeout_at(deadline):
                await self._slot.acquire()
        except TimeoutError:
            raise RunnerError(admission_error) from None

        try:
            now = loop.time()
            if now >= deadline:
                raise RunnerError(admission_error)
            # Recheck the socket after waiting. The launcher owns cleanup
            # even if the previous client timed out or disconnected.
            if not self.available:
                raise RunnerError(f"The {name} runner is not available.")
            limit = min(deadline, now + _PYTHON_TIMEOUT_S)
            run_id = secrets.token_hex(16)
            self.active_run_id = run_id
            async with asyncio.timeout_at(limit), ipc.connect(self.path, self.runner_uid) as peer:
                remaining = limit - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                request = {
                    **workload, "op": "run", "run_id": run_id,
                    "admit_before_ns": time.monotonic_ns() + int(min(3.0, remaining) * 1_000_000_000),
                }
                await ipc.send(peer, request)
                if source is not None:
                    remaining_bytes = workload["size"]
                    while remaining_bytes:
                        chunk = source.read(min(remaining_bytes, 64 * 1024))
                        if not chunk:
                            raise ValueError("Incomplete CSV stream")
                        try:
                            await loop.sock_sendall(peer, chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            # A refusal can arrive before the launcher consumes the file.
                            break
                        remaining_bytes -= len(chunk)
                result = await ipc.receive(peer, max_bytes=max_reply_bytes)
                for reason, message in _REFUSALS.items():
                    if result == {"run_id": run_id, "status": "not_admitted", "reason": reason}:
                        raise RunnerError(message.format(name=name))
                return parse_reply(run_id, result)
        except TimeoutError:
            raise RunnerError(f"The {name} runner timed out.") from None
        except ipc.RunnerIdentityError:
            raise RunnerError(f"The {name} runner identity could not be verified.") from None
        except (OSError, ValueError, RecursionError):
            raise RunnerError(f"The {name} runner did not return a valid result.") from None
        finally:
            self.active_run_id = None
            self._slot.release()


class Mp3InspectionClient:
    def __init__(self, path: Path, runner_uid: int):
        self.path = path
        self.runner_uid = runner_uid
        self._slot = asyncio.Lock()
        self._in_flight = 0

    @classmethod
    def configured(cls) -> "Mp3InspectionClient | None":
        try:
            uid = pwd.getpwnam("omnichat-runner").pw_uid
        except KeyError:
            return None
        if len({0, uid, os.geteuid()}) != 3:
            return None
        return cls(Path("/run/omnichat-launcher/mp3.sock"), uid)

    @property
    def available(self) -> bool:
        return ipc.socket_exists(self.path, self.runner_uid)

    async def duration(self, path: Path) -> int:
        # Keep at most one waiting upload. Waiting uses the same deadline as inspection.
        if self._in_flight >= 2 or not self.available:
            raise OSError("MP3 inspection is unavailable")
        self._in_flight += 1
        try:
            async with asyncio.timeout(_MP3_TIMEOUT_S), self._slot:
                return await self._inspect(path)
        finally:
            self._in_flight -= 1

    async def _inspect(self, path: Path) -> int:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as audio:
            info = os.fstat(audio.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_AUDIO_BYTES:
                raise OSError("Invalid staged audio")
            if not info.st_size:
                raise ValueError("The attachment is not a readable MP3 file.")
            run_id = secrets.token_hex(16)
            loop = asyncio.get_running_loop()
            try:
                async with ipc.connect(self.path, self.runner_uid) as peer:
                    await ipc.send(peer, {
                        "op": "run", "profile": "mp3-inspection", "run_id": run_id, "size": info.st_size,
                        "admit_before_ns": time.monotonic_ns() + _MP3_ADMISSION_S * 1_000_000_000,
                    })
                    remaining = info.st_size
                    while remaining:
                        chunk = audio.read(min(remaining, 64 * 1024))
                        if not chunk:
                            raise OSError("Incomplete staged audio")
                        await loop.sock_sendall(peer, chunk)
                        remaining -= len(chunk)
                    result = await ipc.receive(peer)
            except (ValueError, RecursionError):
                raise OSError("Invalid MP3 runner reply") from None
        if result == {"run_id": run_id, "status": "invalid_mp3"}:
            raise ValueError("The attachment is not a readable MP3 file.")
        if result == {"run_id": run_id, "status": "too_long"}:
            raise ValueError("MP3 recordings can be up to 2 hours long.")
        if (isinstance(result, dict) and result.keys() == {"run_id", "status", "duration_ms"}
                and result["run_id"] == run_id and result["status"] == "ok"
                and type(result["duration_ms"]) is int and 0 < result["duration_ms"] <= MAX_AUDIO_MS):
            return result["duration_ms"]
        raise OSError("Invalid MP3 runner reply")
