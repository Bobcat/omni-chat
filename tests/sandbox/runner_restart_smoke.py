"""Temporary system unit acceptance check. It never submits a workload."""

import errno
import json
import os
from pathlib import Path
import pwd
import socket
import struct
import subprocess
import sys
import time

from runner import ipc, recovery
from tests.sandbox.recovery_probe import control_service


_RUN = "a" * 32
_MISSING = "b" * 32
_HEADER = struct.Struct("!I")


def _check_lab(runtime: Path) -> None:
    if (runtime.parent != Path("/run") or not runtime.name.startswith("omnichat-runner-smoke-")
            or control_service._DIRECTORY_NAME.fullmatch(runtime.name) is None):
        raise SystemExit("Expected a disposable runner test directory")


def _seed_and_crash(state: Path, unit: Path) -> None:
    with recovery.locked_state(state):
        seed = state / "smoke-seeded"
        if seed.exists():
            return
        if "NoNewPrivs:\t1" not in Path("/proc/self/status").read_text().splitlines():
            raise SystemExit("Test runner must keep no-new-privileges enabled")
        for family in (socket.AF_INET, socket.AF_INET6):
            try:
                with socket.socket(family, socket.SOCK_STREAM):
                    raise SystemExit("Test runner can open a network socket")
            except OSError as error:
                if error.errno != errno.EAFNOSUPPORT:
                    raise
        runs = state / "runs"
        runs.mkdir(mode=0o700)
        staged = runs / _RUN
        staged.mkdir(mode=0o700)
        (staged / "runtime-state").write_bytes(b"synthetic stale state")
        job = unit / f"run-{_RUN}"
        job.mkdir()
        child = subprocess.Popen(
            ["/usr/bin/sleep", "30"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        (job / "cgroup.procs").write_text(f"{child.pid}\n")
        if "populated 1" not in (job / "cgroup.events").read_text().splitlines():
            raise SystemExit("Synthetic job did not enter the test cgroup")
        seed.touch(mode=0o600)
        print("PASS seeded a disposable job before the simulated runner crash", flush=True)
        os._exit(73)


def _query(runtime: Path, run_id: str) -> str:
    deadline = time.monotonic() + 10
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(1)
        while True:
            try:
                connection.connect(str(runtime / "control.sock"))
                break
            except (FileNotFoundError, ConnectionRefusedError, PermissionError):
                if time.monotonic() >= deadline:
                    raise SystemExit("Test runner did not open its status socket") from None
                time.sleep(0.05)
        _, peer, _ = struct.unpack("=iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if peer != pwd.getpwnam("omnichat-runner").pw_uid or peer == os.geteuid():
            raise SystemExit("Unexpected runner account on status socket")
        body = json.dumps({"op": "status", "run_id": run_id}).encode()
        connection.sendall(_HEADER.pack(len(body)) + body)
        deadline = time.monotonic() + 2
        size, = _HEADER.unpack(ipc._read_exact(connection, _HEADER.size, deadline))
        if not 0 < size <= 1024:
            raise SystemExit("Unexpected status reply size")
        reply = json.loads(ipc._read_exact(connection, size, deadline))
        if reply.keys() != {"run_id", "status"} or reply["run_id"] != run_id:
            raise SystemExit("Unexpected status reply")
        return reply["status"]


def main():
    if len(sys.argv) == 1:
        state, runtime, unit, app_uid = control_service.startup()
        _check_lab(runtime)
        _seed_and_crash(state, unit)
        control_service.serve(state, runtime, unit, app_uid)
        return
    if len(sys.argv) != 3 or sys.argv[1] not in {"status", "denied"}:
        raise SystemExit("Unknown fixed runner smoke mode")
    mode, raw_runtime = sys.argv[1:]
    runtime = Path(raw_runtime)
    _check_lab(runtime)
    if mode == "status":
        if _query(runtime, _RUN) != "settled" or _query(runtime, _MISSING) != "unknown":
            raise SystemExit("Runner did not preserve the recovered run status")
        print("PASS different app UID sees recovered run settled and unknown run unknown")
    else:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            try:
                connection.connect(str(runtime / "control.sock"))
            except PermissionError:
                print("PASS unrelated UID cannot connect to the runner")
            else:
                raise SystemExit("Unrelated UID reached the runner socket")
