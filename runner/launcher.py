"""One fixed, offline gVisor job at a time. This daemon owns recovery."""

import json
import os
from pathlib import Path
import pwd
import select
import socket
import struct
import subprocess
import sys
import time

from . import fixed_profile, fixture_ipc, gvisor_lifecycle, recovery
from .service import _verified_unit, status_listener


STATE = Path("/var/lib/omnichat-launcher")
RUNTIME = Path("/run/omnichat-launcher")
UNIT_PATH = "/system.slice/omnichat-launcher.service"
UNIT = Path(f"/sys/fs/cgroup{UNIT_PATH}")
_LIMITS = {"memory.max": "167772160", "memory.swap.max": "0", "pids.max": "56", "cpu.max": "25000 100000"}
_PYTHON = ("/usr/bin/python3", "-I", "-B")
_MAX_RECEIPTS = 4096
_MAX_OUTPUT = 4096
_RUN_TIME = 13.0
_RECEIPT_MODE = 0o710


def _require(condition, what: str) -> None:
    if not condition:
        raise RuntimeError(what)


def _assets() -> Path:
    path = Path(os.environ["OMNICHAT_FIXED_PROFILE_DIR"])
    _require(Path(sys.argv[0]) == path / "launcher.pyz", "Expected the fixed launcher package")
    return path


def _same_cgroup(path: Path) -> bool:
    return Path("/proc/self/cgroup").read_text().strip() == f"0::/{path.relative_to('/sys/fs/cgroup')}"


def _account():
    return pwd.getpwnam("omnichat-runner")


def _child(mode: str, run_id: str) -> None:
    _require(fixture_ipc.valid_run_id(run_id), "Invalid launcher run ID")
    assets = _assets()
    runner = _account()
    work = STATE / "runs" / run_id
    group = UNIT / f"run-{run_id}"
    recovery.require_private_directory(work)
    gvisor_lifecycle._check_limits(group, _LIMITS)
    if mode == "attach":
        _require(os.geteuid() == runner.pw_uid != 0 and _same_cgroup(UNIT / "launcher"),
                 "Unexpected launcher child account or cgroup")
        (group / "cgroup.procs").write_text("0\n")
        _require(_same_cgroup(group), "Launcher child did not enter the job cgroup")
        argv = ["/usr/bin/rootlesskit", f"--state-dir={work / 'namespace'}", "--",
                *_PYTHON, str(assets / "launcher.pyz"), "guest", run_id]
        os.execv(argv[0], argv)

    _require(os.geteuid() == 0 and os.getegid() == 0 and _same_cgroup(group),
             "Expected the rootless job namespace and its job cgroup")
    for kind, account_id in (("uid", runner.pw_uid), ("gid", runner.pw_gid)):
        lines = Path(f"/proc/self/{kind}_map").read_text().splitlines()
        rows = [tuple(map(int, row.split())) for row in lines]
        ranges = []
        for line in Path(f"/etc/sub{kind}").read_text().splitlines():
            owner, start, count = line.split(":")
            if owner in {runner.pw_name, str(account_id)}:
                ranges.append((int(start), int(start) + int(count)))
        _require(account_id != 0 and len(rows) > 1 and rows[0] == (0, account_id, 1)
                 and all(inside > 0 and host > 0 and count > 0
                         and any(low <= host and host + count <= high for low, high in ranges)
                         for inside, host, count in rows[1:]), "Unexpected rootless UID or GID mapping")
    fixed_profile.stage_bundle(assets, work)
    runtime = fixed_profile.runtime_command(assets, work)

    def check_cancelled() -> None:
        _require(not (work / "cancelled").exists(), "Fixed guest was cancelled")

    gvisor_lifecycle.run_checked(runtime, work, group, run_id, _LIMITS, 10, check_cancelled)


def _watch(connection: socket.socket, process: subprocess.Popen) -> bool:
    output = bytearray()
    diagnostics = bytearray()
    pipes = [connection, process.stdout, process.stderr]
    deadline = time.monotonic() + _RUN_TIME
    ready_logged = False

    def failed(message: str) -> bool:
        # stderr belongs to the pinned runtime and fixed script, never IPC.
        tail = diagnostics.decode("utf-8", errors="replace")
        tail = "".join(char for char in tail if char.isprintable() or char in "\n\t").strip()
        print(message + (f"\n{tail}" if tail else ""), file=sys.stderr, flush=True)
        return False

    while time.monotonic() < deadline:
        exited = process.poll() is not None
        ready, _, _ = select.select(pipes, [], [], 0 if exited else 0.05)
        if connection in ready:
            # EOF, reset or any extra request bytes terminate this request.
            return False
        if process.stderr in ready:
            chunk = os.read(process.stderr.fileno(), 1024)
            if not chunk:
                pipes.remove(process.stderr)
            diagnostics.extend(chunk)
            del diagnostics[:-_MAX_OUTPUT]
        if process.stdout in ready:
            chunk = os.read(process.stdout.fileno(), min(1024, _MAX_OUTPUT + 1 - len(output)))
            if not chunk:
                pipes.remove(process.stdout)
            output.extend(chunk)
            if len(output) > _MAX_OUTPUT:
                return failed("Fixed guest exceeded its output limit")
            if not ready_logged and output.startswith(b"ready\n"):
                ready_logged = True
                print("Fixed guest ready", flush=True)
        if exited and not ready:
            # A detached process can still hold a pipe open. Do not wait
            # for EOF once the controller has exited and no bytes are ready.
            if process.returncode != 0:
                return failed(f"Fixed guest launcher exited with status {process.returncode}")
            if output != b"ready\n385\n":
                return failed("Fixed guest stdout did not match the fixture")
            return True
    return failed("Fixed guest exceeded its deadline")


def _run_job(connection: socket.socket, assets: Path, request: fixture_ipc.FixtureRequest) -> bool:
    run_id = request.run_id
    work = STATE / "runs" / run_id
    work.mkdir(mode=0o700)
    group = UNIT / f"run-{run_id}"
    group.mkdir()
    for controller, value in _LIMITS.items():
        (group / controller).write_text(value + "\n")
    gvisor_lifecycle._check_limits(group, _LIMITS)
    if time.monotonic_ns() >= request.admit_before_ns:
        print("Fixed guest admission expired", file=sys.stderr, flush=True)
        return False
    if select.select([connection], [], [], 0)[0]:
        return False
    # Keep both guest streams off the service's own journal socket. Only the
    # launcher publishes diagnostics, and stdout must match the fixed result.
    process = subprocess.Popen([*_PYTHON, assets / "launcher.pyz", "attach", run_id],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": _account().pw_dir,
                                    "OMNICHAT_FIXED_PROFILE_DIR": str(assets)})
    try:
        return _watch(connection, process)
    finally:
        try:
            if process.poll() is None:
                (work / "cancelled").touch()
                process.kill()
            process.wait(timeout=3)
        finally:
            process.stdout.close()
            process.stderr.close()


def _reply(connection: socket.socket, payload: dict[str, str]) -> None:
    body = json.dumps(payload).encode()
    try:
        connection.settimeout(1)
        connection.sendall(struct.pack("!I", len(body)) + body)
    except (ConnectionError, TimeoutError):
        pass


def _serve(connection: socket.socket, assets: Path, app_uid: int) -> None:
    try:
        request = fixture_ipc.read_fixture_request(connection, app_uid=app_uid)
    except fixture_ipc.ExpiredFixtureRequest as expired:
        print("Fixed request not admitted: deadline expired", file=sys.stderr, flush=True)
        _reply(connection, {"run_id": expired.run_id, "status": "not_admitted", "reason": "expired"})
        return
    except (PermissionError, ValueError, TimeoutError, ConnectionError, RecursionError):
        print("Fixed request rejected: invalid peer or request", file=sys.stderr, flush=True)
        return
    if sum(1 for _ in (STATE / "settled").iterdir()) >= _MAX_RECEIPTS:
        print("Fixed request not admitted: receipt limit reached", file=sys.stderr, flush=True)
        _reply(connection, {"run_id": request.run_id, "status": "not_admitted", "reason": "receipt_limit"})
        return
    try:
        recovery.reserve(STATE, request.run_id)
    except FileExistsError:
        print("Fixed request rejected: duplicate run ID", file=sys.stderr, flush=True)
        return
    successful = _run_job(connection, assets, request)
    # Never publish if the launcher child could not be reaped or its job
    # cgroup failed to empty. Exit instead and let systemd contain the unit.
    recovery.recover(STATE, UNIT, receipt_mode=_RECEIPT_MODE)
    print("Fixed job settled", flush=True)
    if successful:
        _reply(connection, {"run_id": request.run_id, "status": "ok", "stdout": "385"})


def main() -> None:
    _require(sys.flags.isolated, "Start the fixed launcher with python3 -I")
    if len(sys.argv) == 3 and sys.argv[1] in {"attach", "guest"}:
        _child(sys.argv[1], sys.argv[2])
        return

    runner = _account()
    app_uid = int(os.environ["OMNICHAT_RUNNER_APP_UID"])
    status_uid = pwd.getpwnam("omnichat-status").pw_uid
    pwd.getpwuid(app_uid)
    _require(not sys.argv[1:] and os.geteuid() == runner.pw_uid and os.getegid() == runner.pw_gid
             and set(os.getgroups()) <= {runner.pw_gid} and len({0, runner.pw_uid, status_uid, app_uid}) == 4
             and os.environ.get("STATE_DIRECTORY") == str(STATE) and os.environ.get("RUNTIME_DIRECTORY") == str(RUNTIME),
             "Launcher requires its delegated systemd service and separate accounts")
    _verified_unit(UNIT_PATH)
    assets = _assets()
    fixed_profile.verify_assets(assets)
    _require(os.readlink("/proc/self/ns/net") != (assets / "host-net.txt").read_text().strip()
             and {name for _, name in socket.if_nameindex()} == {"lo"}, "Launcher requires a private network namespace")
    os.umask(0o077)
    with recovery.locked_state(STATE):
        recovery.recover(STATE, UNIT, receipt_mode=_RECEIPT_MODE)
        (UNIT / "cgroup.subtree_control").write_text("+cpu +memory +pids\n")
        _require({"cpu", "memory", "pids"} <= set((UNIT / "cgroup.subtree_control").read_text().split()),
                 "Cannot enable job cgroup controllers")
        with status_listener(RUNTIME, app_uid, name="run.sock") as listener:
            print("Fixed launcher ready", flush=True)
            while True:
                connection, _ = listener.accept()
                with connection:
                    _serve(connection, assets, app_uid)
