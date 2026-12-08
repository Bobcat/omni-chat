"""Client for the fixed, offline gVisor launcher and its status service."""

import asyncio
import os
from pathlib import Path
import pwd
import secrets
import time

from app.tools.contract import ToolError
from . import local_runner


_RUN_SOCKET = Path("/run/omnichat-launcher/run.sock")
_STATUS_SOCKET = Path("/run/omnichat-probe-status/control.sock")
_TIMEOUT_S = 14.0
_REFUSALS = {
    "expired": "The fixed Python probe did not start before its admission deadline.",
    "receipt_limit": "The fixed Python probe did not start because its receipt limit was reached.",
}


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

    @property
    def available(self) -> bool:
        return (self.pending is None and local_runner.socket_exists(self.path, self.runner_uid)
                and local_runner.socket_exists(self.status_path, self.status_uid))

    async def refresh(self) -> None:
        run_id = self.pending
        if run_id is None or self._running or not local_runner.socket_exists(self.status_path, self.status_uid):
            return
        try:
            async with asyncio.timeout(0.5), local_runner.connect(self.status_path, self.status_uid) as peer:
                await local_runner.send(peer, {"op": "status", "run_id": run_id})
                result = await local_runner.receive(peer)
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
            async with asyncio.timeout_at(limit), local_runner.connect(self.path, self.runner_uid) as peer:
                remaining = limit - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                dispatched = True
                await local_runner.send(peer, {
                    "op": "run", "profile": "python-fixture", "run_id": run_id,
                    "admit_before_ns": time.monotonic_ns() + int(min(3.0, remaining) * 1_000_000_000),
                })
                result = await local_runner.receive(peer)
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
        except local_runner.RunnerIdentityError:
            raise ToolError("The fixed Python probe runner identity could not be verified.") from None
        except (OSError, ValueError, RecursionError):
            raise ToolError("The fixed Python probe did not return a valid result.") from None
        finally:
            if definitive or not dispatched:
                self.pending = None
            self._running = False
