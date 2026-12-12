"""Exercise the status service with a read-only launcher receipt directory."""

import json
import os
from pathlib import Path
import pwd
import socket
import struct
import sys
import time

from runner import ipc
from tests.sandbox.recovery_probe import control_service

HANDOFF_ID = "d" * 32
UNKNOWN_ID = "e" * 32


def query(runtime: Path, run_id: str) -> str:
    deadline = time.monotonic() + 10
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(1)
        while True:
            try:
                connection.connect(str(runtime / "control.sock"))
                break
            except (FileNotFoundError, ConnectionRefusedError, PermissionError):
                if time.monotonic() >= deadline:
                    raise SystemExit("The status unit did not open its socket") from None
                time.sleep(0.05)
        _, peer, _ = struct.unpack("=iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if peer != pwd.getpwnam("omnichat-runner").pw_uid or peer == os.geteuid():
            raise SystemExit("Unexpected status socket peer")
        request = json.dumps({"op": "status", "run_id": run_id}).encode()
        connection.sendall(struct.pack("!I", len(request)) + request)
        deadline = time.monotonic() + 2
        size, = struct.unpack("!I", ipc._read_exact(connection, 4, deadline))
        if not 0 < size <= 1024:
            raise SystemExit("Unexpected status reply size")
        response = json.loads(ipc._read_exact(connection, size, deadline))
        if response.keys() != {"run_id", "status"} or response["run_id"] != run_id:
            raise SystemExit("Unexpected status reply")
        return response["status"]


def main():
    if not sys.flags.isolated:
        raise SystemExit("Start the handoff probe with python3 -I")
    if len(sys.argv) == 1:
        state, runtime, unit, app_uid = control_service.startup()
        if not runtime.name.startswith("omnichat-runner-smoke-"):
            raise SystemExit("Expected disposable smoke directories")
        if "NoNewPrivs:\t1" not in Path("/proc/self/status").read_text().splitlines():
            raise SystemExit("Status service must keep no-new-privileges enabled")
        receipts = state / "settled"
        if not os.statvfs(receipts).f_flag & os.ST_RDONLY or os.access(receipts, os.W_OK):
            raise SystemExit("The status service must see the launcher receipts as read-only")
        print("PASS status service has no new privileges and the receipts are mounted read-only", flush=True)
        control_service.serve(state, runtime, unit, app_uid)
        return

    if len(sys.argv) != 3 or sys.argv[1] not in {"before", "after"}:
        raise SystemExit("Unknown handoff probe mode")
    mode, raw_runtime = sys.argv[1:]
    runtime = Path(raw_runtime)
    if (runtime.parent != Path("/run") or not runtime.name.startswith("omnichat-runner-smoke-")
            or control_service._DIRECTORY_NAME.fullmatch(runtime.name) is None):
        raise SystemExit("Expected the disposable status socket")
    expected = "unknown" if mode == "before" else "settled"
    if query(runtime, HANDOFF_ID) != expected or query(runtime, UNKNOWN_ID) != "unknown":
        raise SystemExit(f"App did not see {expected} for the handoff fixture")
    print(f"PASS app saw {expected} {mode} the launcher ran and unknown for an unrelated ID", flush=True)
