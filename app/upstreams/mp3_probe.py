"""Send one staged upload to the fixed, offline MP3 inspection profile."""

import asyncio
import os
from pathlib import Path
import pwd
import secrets
import stat
import time

from . import local_runner


MAX_AUDIO_BYTES = 128 * 1024 * 1024
MAX_AUDIO_MS = 2 * 60 * 60 * 1000
_ADMISSION_S = 10
_TIMEOUT_S = 30


class Mp3Probe:
    def __init__(self, path: Path, runner_uid: int):
        self.path = path
        self.runner_uid = runner_uid
        self._slot = asyncio.Lock()
        self._in_flight = 0

    @classmethod
    def configured(cls) -> "Mp3Probe | None":
        try:
            uid = pwd.getpwnam("omnichat-runner").pw_uid
        except KeyError:
            return None
        if len({0, uid, os.geteuid()}) != 3:
            return None
        return cls(Path("/run/omnichat-launcher/mp3.sock"), uid)

    @property
    def available(self) -> bool:
        return local_runner.socket_exists(self.path, self.runner_uid)

    async def duration(self, path: Path) -> int:
        # Keep at most one waiting upload. Waiting uses the same deadline as inspection.
        if self._in_flight >= 2 or not self.available:
            raise OSError("MP3 inspection is unavailable")
        self._in_flight += 1
        try:
            async with asyncio.timeout(_TIMEOUT_S), self._slot:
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
                async with local_runner.connect(self.path, self.runner_uid) as peer:
                    await local_runner.send(peer, {
                        "op": "run", "profile": "mp3-inspection", "run_id": run_id, "size": info.st_size,
                        "admit_before_ns": time.monotonic_ns() + _ADMISSION_S * 1_000_000_000,
                    })
                    remaining = info.st_size
                    while remaining:
                        chunk = audio.read(min(remaining, 64 * 1024))
                        if not chunk:
                            raise OSError("Incomplete staged audio")
                        await loop.sock_sendall(peer, chunk)
                        remaining -= len(chunk)
                    result = await local_runner.receive(peer)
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
