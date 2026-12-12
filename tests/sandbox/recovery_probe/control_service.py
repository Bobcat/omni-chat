"""Status endpoint for the standalone runner recovery probe."""

import json
import os
from pathlib import Path
import pwd
import re
import socket
import subprocess
import sys

from runner import ipc, recovery
from runner.sandbox import gvisor_lifecycle


_USER = "omnichat-runner"
_GROUP_PATH = "/system.slice/omnichat-runner.service"
_DIRECTORY_NAME = re.compile(r"omnichat-runner(?:-smoke-[A-Za-z0-9]{6})?")


def handle_status(connection: socket.socket, settled_dir: Path, app_uid: int) -> None:
    try:
        request = ipc._read_request(connection, app_uid)
    except (PermissionError, ValueError, TimeoutError, ConnectionError, RecursionError):
        return
    if (not isinstance(request, dict) or request.keys() != {"op", "run_id"}
            or request["op"] != "status" or not ipc.valid_run_id(request["run_id"])):
        return
    run_id = request["run_id"]
    settled = recovery.is_settled(settled_dir, run_id)
    body = json.dumps({"run_id": run_id, "status": "settled" if settled else "unknown"},
                      separators=(",", ":")).encode("utf-8")
    try:
        connection.settimeout(ipc._READ_SECONDS)
        connection.sendall(ipc._HEADER.pack(len(body)) + body)
    except (ConnectionError, TimeoutError):
        pass


def serve(state: Path, runtime: Path, unit: Path, app_uid: int) -> None:
    if not 0 < app_uid != os.geteuid():
        raise RuntimeError("App and runner must use different non-root accounts")
    with recovery.locked_state(state):
        settled_dir = recovery.recover(state, unit)
        with ipc.listen(runtime, app_uid) as listener:
            print("Runner ready for local status queries", flush=True)
            while True:
                connection, _ = listener.accept()
                with connection:
                    handle_status(connection, settled_dir, app_uid)


def _managed_directories() -> tuple[Path, Path]:
    state = Path(os.environ.get("STATE_DIRECTORY", ""))
    runtime = Path(os.environ.get("RUNTIME_DIRECTORY", ""))
    if (state.parent != Path("/var/lib") or runtime.parent != Path("/run")
            or state.name != runtime.name or _DIRECTORY_NAME.fullmatch(state.name) is None):
        raise RuntimeError("Runner requires its systemd-managed state and runtime directories")
    return state, runtime


def startup() -> tuple[Path, Path, Path, int]:
    if not sys.flags.isolated or sys.argv[1:]:
        raise SystemExit("Start the runner with python3 -I and no arguments")
    runner = pwd.getpwnam(_USER)
    if os.geteuid() != runner.pw_uid or runner.pw_uid == 0 or os.getegid() != runner.pw_gid:
        raise SystemExit("Start the runner as omnichat-runner")
    if not set(os.getgroups()) <= {runner.pw_gid}:
        raise SystemExit("Runner must not have supplemental groups")
    try:
        app_uid = int(os.environ["OMNICHAT_RUNNER_APP_UID"])
        pwd.getpwuid(app_uid)
    except (ValueError, KeyError, OverflowError):
        raise SystemExit("Configure the local app UID before starting the runner") from None
    os.umask(0o077)
    state, runtime = _managed_directories()
    return state, runtime, gvisor_lifecycle.verify_unit(_GROUP_PATH), app_uid


def main() -> None:
    try:
        serve(*startup())
    except RuntimeError as error:
        raise SystemExit(f"Runner unavailable: {error}") from None
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("Runner unavailable: recovery or socket setup failed") from None
