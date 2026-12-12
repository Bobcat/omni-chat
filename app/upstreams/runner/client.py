"""App clients for the local launcher and its separate status service."""

import asyncio
from collections.abc import Callable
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
_STATUS_SOCKET = Path("/run/omnichat-probe-status/control.sock")
_PYTHON_TIMEOUT_S = 14.0
MAX_CODE_BYTES = 4096
_MAX_STDOUT_BYTES = 4096
_MAX_PYTHON_REPLY = 6 * _MAX_STDOUT_BYTES + 1024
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
    pass


def valid_code(code: str) -> bool:
    try:
        return bool(code.strip()) and "\0" not in code and len(code.encode("utf-8")) <= MAX_CODE_BYTES
    except UnicodeError:
        return False


def valid_runner_text(value: str) -> bool:
    return all(char.isprintable() or char in "\n\r\t" for char in value)


def _valid_stdout(stdout) -> bool:
    return (isinstance(stdout, str) and valid_runner_text(stdout)
            and len(stdout.encode("utf-8")) <= _MAX_STDOUT_BYTES)


def _python_reply(run_id: str, result: object, *, name: str = "Python") -> str:
    for reason, message in _FAILURES.items():
        if result == {"run_id": run_id, "status": "failed", "reason": reason}:
            raise RunnerError(message.format(name=name))
    if (not isinstance(result, dict) or result.keys() != {"run_id", "status", "stdout"}
            or result["run_id"] != run_id or result["status"] != "ok"
            or not _valid_stdout(result["stdout"])):
        raise ValueError("Unexpected Python reply")
    return result["stdout"]


class PythonRunnerClient:
    def __init__(self, path: Path, runner_uid: int, status_path: Path, status_uid: int):
        self.path = path
        self.runner_uid = runner_uid
        self.status_path = status_path
        self.status_uid = status_uid
        self.pending: str | None = None
        self._running = False

    @classmethod
    def configured(cls, enabled: str) -> Self | None:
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
        return cls(_PYTHON_SOCKET, runner_uid, _STATUS_SOCKET, status_uid)

    @property
    def available(self) -> bool:
        return (self.pending is None and ipc.socket_exists(self.path, self.runner_uid)
                and ipc.socket_exists(self.status_path, self.status_uid))

    async def refresh(self) -> None:
        run_id = self.pending
        if run_id is None or self._running or not ipc.socket_exists(self.status_path, self.status_uid):
            return
        try:
            async with asyncio.timeout(0.5), ipc.connect(self.status_path, self.status_uid) as peer:
                await ipc.send(peer, {"op": "status", "run_id": run_id})
                result = await ipc.receive(peer)
        except (RunnerError, TimeoutError, OSError, ValueError, RecursionError):
            return
        if self.pending == run_id and result == {"run_id": run_id, "status": "settled"}:
            self.pending = None

    async def run(self, deadline: float, *, code: str) -> str:
        if not isinstance(code, str) or not valid_code(code):
            raise RunnerError("Invalid Python code for this runner profile.")
        return await self._exchange(deadline, {"profile": "python-text", "code": code},
                                    max_reply_bytes=_MAX_PYTHON_REPLY, parse_reply=_python_reply)

    async def inspect_csv(self, deadline: float, source: BinaryIO, size: int) -> str:
        return await self._exchange(deadline, {"profile": "csv-inspection", "size": size},
                                    max_reply_bytes=1024, parse_reply=partial(_python_reply, name=_CSV_LABEL),
                                    source=source, name=_CSV_LABEL)

    async def _exchange(self, deadline: float, workload: dict, *, max_reply_bytes: int,
                        parse_reply: Callable[[str, object], str], source: BinaryIO | None = None,
                        name: str = "Python") -> str:
        loop = asyncio.get_running_loop()
        limit = min(deadline, loop.time() + _PYTHON_TIMEOUT_S)
        if not self.available or limit <= loop.time():
            raise RunnerError(f"The {name} runner is not available.")
        # Claim before the first await. All chats share one launcher slot.
        run_id = secrets.token_hex(16)
        self.pending = run_id
        self._running = True
        dispatched = definitive = False
        try:
            async with asyncio.timeout_at(limit), ipc.connect(self.path, self.runner_uid) as peer:
                remaining = limit - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                dispatched = True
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
                        definitive = True
                        raise RunnerError(message.format(name=name))
                try:
                    stdout = parse_reply(run_id, result)
                except RunnerError:
                    definitive = True
                    raise
                definitive = True
                return stdout
        except TimeoutError:
            raise RunnerError(f"The {name} runner timed out.") from None
        except ipc.RunnerIdentityError:
            raise RunnerError(f"The {name} runner identity could not be verified.") from None
        except (OSError, ValueError, RecursionError):
            raise RunnerError(f"The {name} runner did not return a valid result.") from None
        finally:
            if definitive or not dispatched:
                self.pending = None
            self._running = False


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
