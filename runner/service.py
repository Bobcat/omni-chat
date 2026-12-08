"""Local runner control service. No workload is accepted in this phase."""

from contextlib import contextmanager
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import subprocess
import sys

from . import fixture_ipc, recovery


_USER = "omnichat-runner"
_GROUP_PATH = "/system.slice/omnichat-runner.service"
_DIRECTORY_NAME = re.compile(r"omnichat-runner(?:-smoke-[A-Za-z0-9]{6})?")
_UNIT_LIMITS = {
    "memory.max": "402653184",
    "memory.swap.max": "0",
    "pids.max": "128",
    "cpu.max": "50000 100000",
}


def _verified_unit(group_path: str = _GROUP_PATH) -> Path:
    if Path("/proc/self/cgroup").read_text().strip() != f"0::{group_path}/launcher":
        raise RuntimeError("Start the runner in its delegated systemd unit")
    unit = Path(f"/sys/fs/cgroup{group_path}")
    if unit.stat().st_uid != os.geteuid():
        raise RuntimeError("Runner does not own its delegated cgroup")
    launcher = unit / "launcher"
    if ((unit / "cgroup.procs").read_text().split()
            or (launcher / "cgroup.procs").read_text().split() != [str(os.getpid())]
            or any(entry.is_dir() for entry in launcher.iterdir())):
        raise RuntimeError("Unexpected process or cgroup outside managed runs")
    for controller, expected in _UNIT_LIMITS.items():
        setting = unit / controller
        if setting.read_text().strip() != expected or os.access(setting, os.W_OK):
            raise RuntimeError(f"Runner hard limit is missing or writable: {controller}")
    return unit


def _grant_access(path: Path, app_uid: int, mode: str) -> None:
    subprocess.run(["/usr/bin/setfacl", "-m", f"u:{app_uid}:{mode}", "--", path],
                   stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=2)


@contextmanager
def status_listener(runtime: Path, app_uid: int, *, name: str = "control.sock"):
    info = runtime.lstat()
    # The ACL for traversal adds the group execute mask on a restart.
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) not in {0o700, 0o710}):
        raise RuntimeError("Runner socket directory is not private")
    path = runtime / name
    try:
        old = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
            raise RuntimeError("Refusing to replace an unexpected runner socket path")
        path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        try:
            path.chmod(0o600)
            _grant_access(runtime, app_uid, "--x")
            _grant_access(path, app_uid, "rw-")
            listener.listen(8)
            yield listener
        finally:
            path.unlink(missing_ok=True)


def handle_status(connection: socket.socket, settled_dir: Path, app_uid: int,
                  *, owner_uid: int | None = None) -> None:
    try:
        run_id = fixture_ipc.read_status_request(connection, app_uid=app_uid)
    except (PermissionError, ValueError, TimeoutError, ConnectionError, RecursionError):
        return
    settled = recovery.is_settled(settled_dir, run_id, owner_uid=owner_uid)
    try:
        fixture_ipc.send_status(connection, run_id, settled=settled)
    except (ConnectionError, TimeoutError):
        pass


def serve(state: Path, runtime: Path, unit: Path, app_uid: int) -> None:
    if not 0 < app_uid != os.geteuid():
        raise RuntimeError("App and runner must use different non-root accounts")
    with recovery.locked_state(state):
        settled_dir = recovery.recover(state, unit)
        with status_listener(runtime, app_uid) as listener:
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
    return state, runtime, _verified_unit(), app_uid


def main() -> None:
    try:
        serve(*startup())
    except RuntimeError as error:
        raise SystemExit(f"Runner unavailable: {error}") from None
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("Runner unavailable: recovery or socket setup failed") from None
