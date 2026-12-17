"""One offline gVisor job per fixed profile. This daemon owns recovery."""

import codecs
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import pwd
import select
import socket
import struct
import subprocess
import sys
import threading
import time

from . import ipc, recovery
from .profiles import mp3 as mp3_profile
from .profiles import python as python_profile
from .sandbox import bundle, gvisor_lifecycle, nested_runtime


STATE = Path("/var/lib/omnichat-launcher")
RUNTIME = Path("/run/omnichat-launcher")
UNIT_PATH = "/system.slice/omnichat-launcher.service"
UNIT = Path(f"/sys/fs/cgroup{UNIT_PATH}")
_LIMITS = {"memory.max": "167772160", "memory.swap.max": "0", "pids.max": "56", "cpu.max": "25000 100000"}
_PYTHON_LIMITS = {**_LIMITS, "memory.max": "2147483648", "cpu.max": "200000 100000"}
_LAUNCHER_LIMITS = {
    "memory.max": "3221225472", "memory.swap.max": "0", "pids.max": "128", "cpu.max": "225000 100000",
}
_PYTHON = ("/usr/bin/python3", "-I", "-B")
_MAX_RECEIPTS = 4096
_MAX_DIAGNOSTICS = 4096
_RUN_TIME = 13.0
_ADMISSION_LOCK = threading.Lock()
_SETUP_PHASE_FILE = "setup-phase"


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


def _record_phase(work: Path, phase: nested_runtime.SetupPhase) -> None:
    # This file stays in the supervisor's private work directory. The worker
    # and Python guest do not see it. Losing diagnostics must not stop a job.
    temp = work / "setup-phase.next"
    try:
        with temp.open("xb") as marker:
            marker.write(phase.value.encode("ascii"))
        temp.replace(work / _SETUP_PHASE_FILE)
    except OSError:
        pass


def _read_phase(work: Path) -> str:
    try:
        fd = os.open(work / _SETUP_PHASE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as marker:
            return nested_runtime.SetupPhase(marker.read(64).decode("ascii")).value
    except (OSError, ValueError):
        return "unknown"


def _child(mode: str, run_id: str, profile: str = "fixed") -> None:
    _require(ipc.valid_run_id(run_id), "Invalid launcher run ID")
    assets = _assets()
    runner = _account()
    work = STATE / "runs" / run_id
    group = UNIT / f"run-{run_id}"
    pilot = profile in {"python", "csv"}
    limits = _PYTHON_LIMITS if pilot else _LIMITS
    recovery.require_private_directory(work)
    if pilot:
        _record_phase(work, nested_runtime.SetupPhase.ATTACH_CGROUP if mode == "attach"
                      else nested_runtime.SetupPhase.VERIFY_OUTER_NAMESPACE)
    gvisor_lifecycle._check_limits(group, limits)
    if mode == "attach":
        _require(os.geteuid() == runner.pw_uid != 0 and _same_cgroup(UNIT / "launcher"),
                 "Unexpected launcher child account or cgroup")
        (group / "cgroup.procs").write_text("0\n")
        _require(_same_cgroup(group), "Launcher child did not enter the job cgroup")
        argv = ["/usr/bin/rootlesskit", f"--state-dir={work / 'namespace'}", "--pidns", "--",
                *_PYTHON, str(assets / "launcher.pyz"), "guest", run_id]
        if profile != "fixed":
            argv.append(profile)
        if pilot:
            _record_phase(work, nested_runtime.SetupPhase.START_ROOTLESSKIT)
        os.execv(argv[0], argv)

    _require(os.geteuid() == 0 and os.getegid() == 0 and _same_cgroup(group),
             "Expected the rootless job namespace and its job cgroup")
    app = pwd.getpwuid(int(os.environ["OMNICHAT_RUNNER_APP_UID"]))
    nested_runtime.verify_outer_map("uid", runner.pw_name, runner.pw_uid, {app.pw_uid})
    nested_runtime.verify_outer_map("gid", runner.pw_name, runner.pw_gid, {app.pw_gid})

    def check_cancelled() -> None:
        _require(not (work / "cancelled").exists(), "Fixed guest was cancelled")

    # This /tmp exists only in RootlessKit's mount namespace. Supervisor
    # receipts and the cancellation marker remain in the outer state tree.
    try:
        nested_runtime.run(assets, group, run_id, limits, os.environ["OMNICHAT_LAUNCHER_MOUNT_NS"],
                           (STATE, STATE / "settled", work), check_cancelled,
                           launcher_pid_ns=os.environ["OMNICHAT_LAUNCHER_PID_NS"],
                           mp3=work / "input.mp3" if profile == "mp3" else None,
                           code=work / "code.py" if pilot else None,
                           csv_input=work / "input.csv" if profile == "csv" else None,
                           report_phase=(lambda phase: _record_phase(work, phase)) if pilot else None)
    except (gvisor_lifecycle.GuestFailed, gvisor_lifecycle.GuestDeadline) as error:
        if not pilot:
            raise
        # RootlessKit flattens child exit codes. Only the supervisor can
        # record this fixed outcome in the runner-private work directory.
        with (work / "guest-outcome").open("xb") as outcome:
            outcome.write(b"deadline" if isinstance(error, gvisor_lifecycle.GuestDeadline) else b"failed")
        raise SystemExit(1) from None


def _watch(connection: socket.socket, process: subprocess.Popen, *, mp3: bool = False,
           pilot_outcome: Path | None = None) -> bool | dict:
    pilot = pilot_outcome is not None
    label = "MP3" if mp3 else "Python" if pilot else "Fixed"
    output = bytearray()
    diagnostics = bytearray()
    pipes = [connection, process.stdout, process.stderr]
    deadline = time.monotonic() + _RUN_TIME
    ready_logged = False
    stdout_limit = ipc.MAX_PYTHON_STDOUT_BYTES if pilot else _MAX_DIAGNOSTICS

    def failed(message: str, reason: str = "failed") -> bool | dict:
        # A media parser or Python program may include request data in stderr.
        if pilot_outcome is not None:
            work = pilot_outcome.parent
            run_id = work.name if ipc.valid_run_id(work.name) else "unknown"
            message += (f" run_id={run_id} phase={_read_phase(work)}"
                        f" reason={reason} launcher_exit={process.returncode}")
        tail = "" if mp3 or pilot else diagnostics.decode("utf-8", errors="replace")
        tail = "".join(char for char in tail if char.isprintable() or char in "\n\t").strip()
        print(message + (f"\n{tail}" if tail else ""), file=sys.stderr, flush=True)
        return {"status": "failed", "reason": reason} if pilot else False

    def python_output(*, stopped: bool = False) -> dict:
        try:
            stdout = codecs.getincrementaldecoder("utf-8")().decode(output[:stdout_limit], final=not stopped)
        except UnicodeError:
            return failed("Python guest returned invalid UTF-8", "invalid_output")
        if not all(ch.isprintable() or ch in "\n\r\t" for ch in stdout):
            return failed("Python guest returned non-text output", "invalid_output")
        if len(output) <= ipc.MAX_PYTHON_OUTPUT_BYTES:
            return {"status": "ok", "stdout": stdout}
        preview = codecs.getincrementaldecoder("utf-8")().decode(output[:ipc.MAX_PYTHON_OUTPUT_BYTES], final=False)
        lines, newline, _tail = preview.rpartition("\n")
        return {"status": "partial", "stdout": lines + newline if newline else preview, "stopped": stopped}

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
            if not mp3:
                diagnostics.extend(chunk)
                if pilot and len(diagnostics) > _MAX_DIAGNOSTICS:
                    return failed("Python guest exceeded its stderr limit", "output_limit")
                del diagnostics[:-_MAX_DIAGNOSTICS]
        if process.stdout in ready:
            chunk = os.read(process.stdout.fileno(), min(1024, stdout_limit + 1 - len(output)))
            if not chunk:
                pipes.remove(process.stdout)
            output.extend(chunk)
            if len(output) > stdout_limit:
                if pilot:
                    return python_output(stopped=True)
                return failed(f"{label} guest exceeded its output limit", "output_limit")
            if not pilot and not ready_logged and output.startswith(b"ready\n"):
                ready_logged = True
                print(f"{label} guest ready", flush=True)
        if exited and not ready:
            # A detached process can still hold a pipe open. Do not wait
            # for EOF once the controller has exited and no bytes are ready.
            if process.returncode != 0:
                if pilot_outcome is not None:
                    try:
                        with pilot_outcome.open("rb") as outcome:
                            reason = outcome.read(9)
                    except FileNotFoundError:
                        reason = b""
                    if reason == b"failed":
                        result = failed("Python script exited with an error")
                        for line in reversed(diagnostics.split(b"\n")):
                            if line.startswith(python_profile.DIAGNOSTIC_PREFIX):
                                detail = line[len(python_profile.DIAGNOSTIC_PREFIX):]
                                text = detail.decode("utf-8", errors="replace")
                                if len(text.encode("utf-8")) <= ipc.MAX_PYTHON_DIAGNOSTIC_BYTES and text.isprintable():
                                    result["diagnostic"] = text
                                break
                        return result
                    if reason == b"deadline":
                        return failed("Python script exceeded its deadline", "deadline")
                    return failed("Python runtime could not complete its verified setup", "runtime_failed")
                return failed(f"{label} guest launcher exited with status {process.returncode}")
            if mp3:
                return mp3_profile.outcome(bytes(output)) or failed("MP3 guest returned an invalid result")
            if pilot:
                return python_output()
            if output != b"ready\n385\n":
                return failed("Fixed guest stdout did not match the fixture")
            return True
    return failed(f"{label} guest exceeded its deadline", "deadline")


def _run_job(connection: socket.socket, assets: Path, request: ipc.JobRequest, app_uid: int) -> bool | dict:
    run_id = request.run_id
    work = STATE / "runs" / run_id
    work.mkdir(mode=0o700)
    mp3 = isinstance(request, ipc.Mp3Request)
    pilot = isinstance(request, ipc.PythonRequest)
    limits = _PYTHON_LIMITS if pilot else _LIMITS
    csv = isinstance(request, ipc.CsvRequest)
    if mp3:
        try:
            ipc.spool_file(connection, request, work / "input.mp3")
        except (OSError, ValueError):
            return False
    elif pilot:
        script = work / "code.py"
        script.write_bytes(request.code)
        script.chmod(0o444)
        if csv:
            try:
                ipc.spool_file(connection, request, work / "input.csv")
            except (OSError, ValueError):
                return {"status": "not_admitted", "reason": "expired"}
    group = UNIT / f"run-{run_id}"
    group.mkdir()
    for controller, value in limits.items():
        (group / controller).write_text(value + "\n")
    gvisor_lifecycle._check_limits(group, limits)
    if time.monotonic_ns() >= request.admit_before_ns:
        label = "MP3" if mp3 else "Python" if pilot else "Fixed"
        print(f"{label} guest admission expired", file=sys.stderr, flush=True)
        return {"status": "not_admitted", "reason": "expired"} if pilot else False
    if select.select([connection], [], [], 0)[0]:
        return False
    # Keep both guest streams off the service's own journal socket. Only the
    # launcher publishes diagnostics, and only bounded profile output is returned.
    command = [*_PYTHON, assets / "launcher.pyz", "attach", run_id]
    if mp3:
        command.append("mp3")
    elif pilot:
        command.append("csv" if csv else "python")
    process = subprocess.Popen(command,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": _account().pw_dir,
                                    "OMNICHAT_FIXED_PROFILE_DIR": str(assets),
                                    "OMNICHAT_RUNNER_APP_UID": str(app_uid),
                                    "OMNICHAT_LAUNCHER_MOUNT_NS": os.readlink("/proc/self/ns/mnt"),
                                    "OMNICHAT_LAUNCHER_PID_NS": os.readlink("/proc/self/ns/pid")})
    try:
        return _watch(connection, process, mp3=True) if mp3 else (
            _watch(connection, process, pilot_outcome=work / "guest-outcome") if pilot else _watch(connection, process)
        )
    finally:
        try:
            if process.poll() is None:
                (work / "cancelled").touch()
                process.kill()
            process.wait(timeout=3)
        finally:
            process.stdout.close()
            process.stderr.close()


def _reply(connection: socket.socket, payload: dict) -> None:
    body = json.dumps(payload).encode()
    try:
        connection.settimeout(1)
        connection.sendall(struct.pack("!I", len(body)) + body)
    except (ConnectionError, TimeoutError):
        pass


def _serve(connection: socket.socket, assets: Path, app_uid: int, *, mp3: bool = False, pilot: bool = False) -> None:
    label = "MP3" if mp3 else "Python" if pilot else "Fixed"
    try:
        read_request = (ipc.read_mp3_request if mp3 else
                        ipc.read_python_request if pilot else ipc.read_fixture_request)
        request = read_request(connection, app_uid=app_uid)
    except ipc.ExpiredJobRequest as expired:
        print(f"{label} request not admitted: deadline expired", file=sys.stderr, flush=True)
        _reply(connection, {"run_id": expired.run_id, "status": "not_admitted", "reason": "expired"})
        return
    except (PermissionError, ValueError, TimeoutError, ConnectionError, RecursionError):
        print(f"{label} request rejected: invalid peer or request", file=sys.stderr, flush=True)
        return
    with _ADMISSION_LOCK:
        if not mp3:
            retained = recovery.prune_settled(STATE / "settled")
            if retained + sum(1 for _ in (STATE / "pending").iterdir()) >= _MAX_RECEIPTS:
                print(f"{label} request not admitted: receipt limit reached", file=sys.stderr, flush=True)
                _reply(connection, {"run_id": request.run_id, "status": "not_admitted", "reason": "receipt_limit"})
                return
        try:
            recovery.reserve(STATE, request.run_id, mp3=mp3)
        except FileExistsError:
            print(f"{label} request rejected: duplicate run ID", file=sys.stderr, flush=True)
            return
    started = time.monotonic()
    result = _run_job(connection, assets, request, app_uid)
    # Never publish if the launcher child could not be reaped or its job
    # cgroup failed to empty. Exit instead and let systemd contain the unit.
    with _ADMISSION_LOCK:
        recovery.settle_run(STATE, UNIT, request.run_id, mp3=mp3)
    if pilot:
        outcome = result["status"] if isinstance(result, dict) else "no_result"
        elapsed_ms = int((time.monotonic() - started) * 1000)
        print(f"Python job settled run_id={request.run_id} status={outcome} elapsed_ms={elapsed_ms}", flush=True)
    else:
        print(f"{label} job settled", flush=True)
    if mp3:
        _reply(connection, {"run_id": request.run_id, **(result or {"status": "unavailable"})})
    elif pilot and result:
        _reply(connection, {"run_id": request.run_id, **result})
    elif result:
        _reply(connection, {"run_id": request.run_id, "status": "ok", "stdout": "385"})


def _listen(listener: socket.socket, assets: Path, app_uid: int, *, mp3: bool = False, pilot: bool = False) -> None:
    while True:
        connection, _ = listener.accept()
        with connection:
            # Keep each socket serial through teardown, even if its client
            # disconnects. A cleanup error must escape and restart the unit.
            _serve(connection, assets, app_uid, mp3=mp3, pilot=pilot)


def _listen_mp3(listener: socket.socket, assets: Path, app_uid: int) -> None:
    try:
        _listen(listener, assets, app_uid, mp3=True)
    except BaseException as error:
        # Same recovery boundary as a fatal failure in the Python listener.
        print(f"MP3 launcher failed before settlement ({type(error).__name__})", file=sys.stderr, flush=True)
        os._exit(1)


def _verify_mp3_asset(assets: Path) -> None:
    executable = assets / "ffprobe"
    bundle.trusted_file(executable)
    with executable.open("rb") as binary:
        _require(hashlib.file_digest(binary, "sha256").hexdigest() == mp3_profile.FFPROBE_SHA256,
                 "Pinned ffprobe asset does not match")


def main() -> None:
    _require(sys.flags.isolated, "Start the fixed launcher with python3 -I")
    if len(sys.argv) == 3 and sys.argv[1] in {"attach", "guest"}:
        _child(sys.argv[1], sys.argv[2])
        return
    if len(sys.argv) == 4 and sys.argv[1] in {"attach", "guest"} and sys.argv[3] in {"mp3", "python", "csv"}:
        _child(sys.argv[1], sys.argv[2], sys.argv[3])
        return

    runner = _account()
    app_uid = int(os.environ["OMNICHAT_RUNNER_APP_UID"])
    pwd.getpwuid(app_uid)
    _require(not sys.argv[1:] and os.geteuid() == runner.pw_uid and os.getegid() == runner.pw_gid
             and set(os.getgroups()) <= {runner.pw_gid} and len({0, runner.pw_uid, app_uid}) == 3
             and os.environ.get("STATE_DIRECTORY") == str(STATE) and os.environ.get("RUNTIME_DIRECTORY") == str(RUNTIME),
             "Launcher requires its delegated systemd service and separate accounts")
    gvisor_lifecycle.verify_unit(UNIT_PATH, limits=_LAUNCHER_LIMITS)
    assets = _assets()
    bundle.verify_assets(assets)
    mp3 = os.environ.get("OMNICHAT_MP3_INSPECTION") == "1"
    pilot = os.environ.get("OMNICHAT_RUN_PYTHON") == "1"
    if mp3:
        _verify_mp3_asset(assets)
    if pilot:
        bundle.verify_python_libs(assets)
    _require(os.readlink("/proc/self/ns/net") != (assets / "host-net.txt").read_text().strip()
             and {name for _, name in socket.if_nameindex()} == {"lo"}, "Launcher requires a private network namespace")
    os.umask(0o077)
    with recovery.locked_state(STATE):
        settled = recovery.recover(STATE, UNIT)
        recovery.prune_settled(settled)
        (UNIT / "cgroup.subtree_control").write_text("+cpu +memory +pids\n")
        _require({"cpu", "memory", "pids"} <= set((UNIT / "cgroup.subtree_control").read_text().split()),
                 "Cannot enable job cgroup controllers")
        with ExitStack() as sockets:
            name = "python.sock" if pilot else "run.sock"
            listener = sockets.enter_context(ipc.listen(RUNTIME, app_uid, name=name))
            if mp3:
                inspection = sockets.enter_context(ipc.listen(RUNTIME, app_uid, name="mp3.sock"))
                threading.Thread(target=_listen_mp3, args=(inspection, assets, app_uid), daemon=True).start()
            print("Fixed launcher ready", flush=True)
            _listen(listener, assets, app_uid, pilot=pilot)
