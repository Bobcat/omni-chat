"""gVisor socket test that accepts only fixed arithmetic fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time


SCRIPT = Path(__file__).resolve()
LAB = SCRIPT.parent
SOCKET_PATH = LAB / "wire" / "fixture.sock"
IMAGE = LAB / "image"
MANIFEST = LAB / "python-sha256.json"
IMAGE_FILES = (
    "usr/bin/python3.12",
    "lib64/ld-linux-x86-64.so.2",
    "lib/x86_64-linux-gnu/libc.so.6",
    "lib/x86_64-linux-gnu/libm.so.6",
    "lib/x86_64-linux-gnu/libz.so.1",
    "lib/x86_64-linux-gnu/libexpat.so.1",
    "usr/lib/python3.12/os.py",
    "usr/lib/python3.12/encodings/__init__.py",
    "usr/lib/python3.12/encodings/aliases.py",
    "usr/lib/python3.12/encodings/utf_8.py",
    "usr/lib/python3.12/encodings/ascii.py",
)
OUTPUT_LIMIT = 65536
DIAGNOSTIC_LIMIT = 4096
EXPECTED_OUTPUT = "385"
RUN_SECONDS = 10
SUPERVISOR_SECONDS = 27
CANCEL_NAME = "cancelled"
READY = b"ready\n"
RESTART_ID = "c" * 32
RESTART_GROUP = f"run-{RESTART_ID}"
RESTART_EXIT = 73
HANDOFF_ID = "d" * 32
FIXTURE_CHECKS = """\
import os

with open("/proc/gvisor/kernel_is_gvisor", "rb"):
    pass
assert os.geteuid() == os.getegid() == 65534
assert not os.path.exists("/dev/nvidiactl")
assert not os.path.exists("/home")
with open("/proc/self/status") as status:
    caps = next(line for line in status if line.startswith("CapEff:"))
    assert int(caps.split()[1], 16) == 0
"""
FIXTURE_RESULT = "print(sum(i * i for i in range(1, 11)))\n"
FIXTURE_SOURCE = FIXTURE_CHECKS + FIXTURE_RESULT
HOLD_SOURCE = FIXTURE_CHECKS + 'import time\nprint("ready", flush=True)\ntime.sleep(5)\n' + FIXTURE_RESULT


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stage_image():
    """Copy only the installed Ubuntu Python files the fixed script needs."""
    manifest = {}
    for relative in IMAGE_FILES:
        source = (Path("/") / relative).resolve(strict=True)
        if not source.is_file() or source.stat().st_uid != 0 or source.stat().st_mode & 0o022:
            raise SystemExit(f"Untrusted system Python file: {relative}")
        target = IMAGE / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o555 if relative == IMAGE_FILES[0] or relative.startswith("lib") else 0o444)
        manifest[relative] = digest(target)
    MANIFEST.write_text(json.dumps(manifest, sort_keys=True) + "\n")


def verify_image():
    manifest = json.loads(MANIFEST.read_text())
    probe.require(manifest.keys() == set(IMAGE_FILES), "Unexpected Python image inventory")
    owner = LAB.stat().st_uid
    for relative, expected in manifest.items():
        file = IMAGE / relative
        parts = (file, *file.parents)
        for path in parts[:parts.index(LAB)]:
            probe.require(not path.is_symlink() and path.stat().st_uid == owner != os.geteuid()
                          and not os.access(path, os.W_OK),
                          f"Python image is not operator-owned and read-only: {relative}")
        probe.require(file.is_file() and digest(file) == expected, f"Python image digest mismatch: {relative}")


def python_spec(workdir, name="alpha"):
    # Keep the read-only root, namespace set, non-root credentials and tmpfs
    # from the BusyBox probe. No interpreter options come from the socket.
    config = probe.fixture_spec(workdir, name, 30001)
    config["process"]["args"] = ["/usr/bin/python3.12", "-I", "-B", "-S", "/fixture.py"]
    config["process"]["env"] = ["LC_ALL=C"]
    return config


class FixtureCancelled(Exception):
    pass


def reject_cancelled(cancel_path):
    if cancel_path.exists():
        raise FixtureCancelled("Python fixture client disconnected")


def restart_state():
    expected = Path("/var/lib") / f"omnichat-gvisor-restart-{LAB.name.rsplit('.', 1)[-1]}"
    probe.require(os.environ.get("STATE_DIRECTORY") == str(expected), "Expected the disposable restart state directory")
    require_private(expected)
    return expected


def require_private(path):
    info = path.lstat()
    probe.require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                  and stat.S_IMODE(info.st_mode) == 0o700, "Restart staging is not private")


def verify_workdir(workdir, name):
    if name != RESTART_GROUP:
        probe.verify_workdir(workdir)
        return
    expected = restart_state() / "runs" / RESTART_ID
    probe.require(workdir == expected, "Expected the fixed restart work directory")
    require_private(expected.parent)
    require_private(expected)


def run_lifecycle(workdir, bundle, group):
    cancel_path = workdir.parent / CANCEL_NAME
    try:
        gvisor_lifecycle.run_checked(
            probe.runtime_command(workdir), bundle, group, group.name, probe.RUN_LIMITS,
            RUN_SECONDS, lambda: reject_cancelled(cancel_path),
        )
    except RuntimeError as error:
        raise SystemExit(str(error)) from None


def launch(workdir, name="alpha", hold=False):
    verify_workdir(workdir.parent, name)
    probe.require(workdir.name == "concurrent" and workdir.is_dir() and not workdir.is_symlink()
                  and workdir.stat().st_uid == os.geteuid(), "Unexpected Python fixture directory")
    group = probe.delegated_unit() / name
    probe.check_limits(group, probe.RUN_LIMITS)
    (group / "cgroup.procs").write_text("0\n")
    probe.require(probe.current_cgroup() == group, "Python launcher did not enter its bounded cgroup")
    probe.verify_runtime(probe.RUNSC)
    verify_image()

    bundle = workdir / name
    bundle.mkdir(mode=0o700)
    root = bundle / "rootfs"
    for relative in IMAGE_FILES:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(IMAGE / relative, target)
        target.chmod((IMAGE / relative).stat().st_mode & 0o555)
    for subdir in ("proc", "tmp", "dev"):
        (root / subdir).mkdir()
    script = root / "fixture.py"
    script.write_text(HOLD_SOURCE if hold else FIXTURE_SOURCE)
    script.chmod(0o444)
    # The runner's private umask applies to staging, not to the guest's
    # read-only root. Only the guest tree needs traversal by UID 65534.
    for path in root.rglob("*"):
        if path.is_dir():
            path.chmod(0o755)
    root.chmod(0o755)
    (bundle / "config.json").write_text(json.dumps(python_spec(workdir, "alpha" if name == RESTART_GROUP else name)))
    run_lifecycle(workdir, bundle, group)


def read_pipes(process, seconds, *, limit=OUTPUT_LIMIT, on_tick=None, on_ready=None):
    deadline = time.monotonic() + seconds
    stdout = bytearray()
    stderr = bytearray()
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ, stdout)
        if process.stderr is not None:
            streams.register(process.stderr, selectors.EVENT_READ, stderr)
        while True:
            if on_tick is not None:
                on_tick()
            remaining = deadline - time.monotonic()
            probe.require(remaining > 0, "Python fixture deadline expired")
            exited = process.poll() is not None
            ready = streams.select(0 if exited else min(0.02, remaining))
            if exited and not ready:
                # The detached Sentry may still hold the pipe. Teardown will
                # close it. Do not wait for EOF once the controller has exited.
                return bytes(stdout), bytes(stderr)
            for key, _ in ready:
                buffer = key.data
                chunk = os.read(key.fd, min(4096, limit + 1 - len(buffer)))
                if not chunk:
                    streams.unregister(key.fileobj)
                    continue
                buffer.extend(chunk)
                probe.require(len(buffer) <= limit, "Python fixture output limit exceeded")
                if buffer is stdout and on_ready is not None and stdout.startswith(READY):
                    on_ready()
                    on_ready = None


def collect_output(process, cancel_path, *, on_ready=None):
    stdout, stderr = read_pipes(process, RUN_SECONDS, limit=OUTPUT_LIMIT,
                                on_tick=lambda: reject_cancelled(cancel_path), on_ready=on_ready)
    reject_cancelled(cancel_path)
    if process.returncode != 0:
        # This is local lab output from a fixed script, never model code.
        tail = stderr[-DIAGNOSTIC_LIMIT:].decode("utf-8", errors="replace")
        tail = "".join(char for char in tail if char.isprintable() or char in "\n\t").strip()
        raise SystemExit(f"Python fixture exited with status {process.returncode}"
                         + (f"\n{tail}" if tail else " (no stderr)"))
    return stdout


def run_inside(workdir, name="alpha", hold=False):
    verify_workdir(workdir, name)
    unit = probe.delegated_unit()
    (unit / "cgroup.subtree_control").write_text("+cpu +memory +pids\n")
    probe.require({"cpu", "memory", "pids"} <= set((unit / "cgroup.subtree_control").read_text().split()),
                  "Required controllers are not enabled in the delegated subtree")
    scenario = workdir / "concurrent"
    scenario.mkdir(mode=0o700)
    group = probe.allocate_group(unit, name, allowed={RESTART_GROUP} if name == RESTART_GROUP else probe.FIXTURES)
    process = None
    fixture_error = None
    cancelled = False
    cancel_path = workdir / CANCEL_NAME

    def forward_ready():
        sys.stdout.buffer.write(READY)
        sys.stdout.buffer.flush()

    try:
        reject_cancelled(cancel_path)
        process = subprocess.Popen(
            [*probe.PYTHON, SCRIPT, "--launch", scenario, name, "hold" if hold else "quick"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        result = collect_output(process, cancel_path, on_ready=forward_ready if hold else None)
        expected = (EXPECTED_OUTPUT + "\n").encode()
        probe.require(result == (READY + expected if hold else expected), "Unexpected Python fixture stdout")
    except FixtureCancelled:
        cancelled = True
    except BaseException as error:
        fixture_error = error
        raise
    finally:
        try:
            probe.cleanup_fixture(scenario, name, group, process, drain=False)
        except BaseException:
            if fixture_error is not None:
                print(f"Python fixture error before teardown: {fixture_error}", file=sys.stderr, flush=True)
            raise
        finally:
            if process is not None:
                process.stdout.close()
                process.stderr.close()
    if cancelled:
        sys.stdout.buffer.write(b"cancelled\n")
    else:
        print("PASS Sentry verified before starting Python", file=sys.stderr, flush=True)
        sys.stdout.buffer.write(expected)
    sys.stdout.buffer.flush()


def check_context(inside):
    runner = pwd.getpwnam(probe.RUNNER_NAME)
    if inside:
        probe.verify_inner_runner(runner)
    else:
        probe.require(os.geteuid() == runner.pw_uid != 0 and os.getegid() == runner.pw_gid,
                      "Start as omnichat-runner, not root")
        probe.require(set(os.getgroups()) <= {runner.pw_gid}, "Unexpected runner group")
        probe.verify_operator_files()
    for file in (SCRIPT, LAB / "fixture_ipc.py", MANIFEST):
        probe.require(file.is_file() and not file.is_symlink()
                      and file.stat().st_uid == LAB.stat().st_uid != os.geteuid()
                      and not os.access(file, os.W_OK),
                      f"Stage read-only lab files: {file.name}")
    probe.require(os.readlink("/proc/self/ns/net") != (LAB / "host-net.txt").read_text().strip(),
                  "The lab must run in a private network namespace")
    probe.require({name for _, name in socket.if_nameindex()} == {"lo"}, "Unexpected lab network interface")
    return runner


def watch_client(connection, cancel_path):
    if cancel_path.exists():
        return
    try:
        connection.recv(1)
    except BlockingIOError:
        return
    except (ConnectionResetError, ConnectionAbortedError):
        pass
    # EOF, reset, or any extra request bytes end this one-request session.
    cancel_path.touch()


def run_rootless(connection, workdir, runner, admit_before_ns, *, name="alpha", on_ready=None):
    cancel_path = workdir / CANCEL_NAME
    connection.setblocking(False)
    watch_client(connection, cancel_path)
    if cancel_path.exists():
        return None
    probe.require(time.monotonic_ns() < admit_before_ns, "Fixture admission expired")
    environment = {"PATH": "/usr/bin:/bin", "HOME": runner.pw_dir, "LC_ALL": "C"}
    if name == RESTART_GROUP:
        environment["STATE_DIRECTORY"] = str(restart_state())
    process = subprocess.Popen(
        ["/usr/bin/rootlesskit", f"--state-dir={workdir}/namespace", "--",
         *probe.PYTHON, SCRIPT, "--inside", workdir, name, "hold" if on_ready is not None else "quick"],
        env=environment,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
    )
    try:
        output, _ = read_pipes(process, SUPERVISOR_SECONDS, on_tick=lambda: watch_client(connection, cancel_path),
                               on_ready=on_ready)
    except BaseException:
        cancel_path.touch()
        # Give the inner supervisor a bounded chance to reap and clean its
        # cgroup. The enclosing systemd unit stops the full tree if it stalls.
        process.wait(timeout=3)
        raise
    finally:
        process.stdout.close()
    return process.returncode, output, cancel_path.exists()


def send_reply(connection, reply):
    body = json.dumps(reply).encode()
    connection.sendall(struct.pack("!I", len(body)) + body)


def serve_connection(connection, runner, app_uid, name="alpha", hold=False, *, ready_reply=True):
    request = fixture_ipc.read_fixture_request(connection, app_uid=app_uid)
    with tempfile.TemporaryDirectory(prefix="omnichat-gvisor-fixtures-", dir="/tmp") as workdir:
        workdir = Path(workdir)

        def send_ready():
            cancel_path = workdir / CANCEL_NAME
            watch_client(connection, cancel_path)
            if not cancel_path.exists():
                if not ready_reply:
                    print("PASS fixed guest is ready for the external cancellation check", flush=True)
                    return
                try:
                    send_reply(connection, {"run_id": request.run_id, "status": "ready"})
                except (ConnectionError, BlockingIOError):
                    cancel_path.touch()

        result = run_rootless(connection, workdir, runner, request.admit_before_ns,
                              name=name, on_ready=send_ready if hold else None)

    if result is None:
        print("Client disconnected before fixture admission", flush=True)
        return None
    status, output, cancelled = result
    lines = output.decode().splitlines()
    if hold and lines[:1] == ["ready"]:
        lines.pop(0)
    elif hold and not cancelled:
        raise SystemExit(f"{name}: guest did not report readiness")
    empty = f"{name} cgroup empty"
    if status != 0:
        if lines and lines[0].startswith(empty):
            print(lines[0], flush=True)
        raise SystemExit(f"Python fixture failed in the runner (status {status})")
    expected = {EXPECTED_OUTPUT, "cancelled"} if cancelled else {EXPECTED_OUTPUT}
    probe.require(len(lines) == 2 and lines[0].startswith(empty)
                  and lines[1] in expected, "Unexpected fixture result or teardown")
    print(lines[0], flush=True)
    if cancelled:
        if hold and not ready_reply:
            probe.require(lines[1] == "cancelled", "The held guest finished before the external client stopped")
        print(f"{name}: client disconnected. Fixture teardown confirmed.", flush=True)
        return lines[1]
    connection.settimeout(1)
    send_reply(connection, {"run_id": request.run_id, "status": "ok", "stdout": lines[1]})
    if not hold and not ready_reply:
        print("PASS sent 385 to the external client", flush=True)
    return "ok"


def serve_disconnect(listener, runner, app_uid, unit):
    with listener.accept()[0] as alpha, listener.accept()[0] as beta, ThreadPoolExecutor(2) as pool:
        first = pool.submit(serve_connection, alpha, runner, app_uid, "alpha", True)
        sibling = pool.submit(serve_connection, beta, runner, app_uid, "beta", True)
        probe.require(first.result() == "cancelled", "Alpha did not stop on client disconnect")
        events = unit / "beta" / "cgroup.events"
        probe.require(not (unit / "alpha").exists() and events.is_file()
                      and "populated 1" in events.read_text().splitlines(),
                      "Beta was not still running after alpha was removed")
        print("PASS alpha removed while beta cgroup remained populated", flush=True)
        probe.require(sibling.result() == "ok" and not (unit / "beta").exists(),
                      "Beta did not complete and clean up normally")


def serve(hold=False, *, external=False):
    runner = check_context(inside=False)
    unit = probe.delegated_unit()
    probe.verify_runtime(probe.RUNSC)
    verify_image()
    app_uid = LAB.stat().st_uid
    probe.require(app_uid > 0 and app_uid != runner.pw_uid, "Expected a separate non-root lab operator")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        os.umask(0o077)
        listener.bind(str(SOCKET_PATH))
        subprocess.run(["/usr/bin/setfacl", "-m", f"u:{app_uid}:rw", "--", SOCKET_PATH],
                       check=True, stdin=subprocess.DEVNULL, timeout=2)
        disconnect_probe = hold and not external
        listener.listen(2 if disconnect_probe else 1)
        listener.settimeout(45 if external else 15)
        print("PASS runner verified runtime, image and host limits", flush=True)
        if disconnect_probe:
            serve_disconnect(listener, runner, app_uid, unit)
        else:
            with listener.accept()[0] as connection:
                serve_connection(connection, runner, app_uid, hold=hold, ready_reply=not external)


def serve_restart():
    runner = check_context(inside=False)
    unit = probe.delegated_unit()
    os.umask(0o077)
    state = restart_state()
    runs = state / "runs"
    package = LAB / "restart-recovery.pyz"
    probe.require(package.is_file() and not package.is_symlink()
                  and package.stat().st_uid == LAB.stat().st_uid != os.geteuid()
                  and not os.access(package, os.W_OK), "Expected read-only restart recovery code")
    if runs.exists():
        subprocess.run(["/usr/bin/setpriv", "--no-new-privs", "--", *probe.PYTHON, package, RESTART_ID],
                       stdin=subprocess.DEVNULL, check=True, timeout=15)
        return

    probe.verify_runtime(probe.RUNSC)
    verify_image()
    runs.mkdir(mode=0o700)
    workdir = runs / RESTART_ID
    workdir.mkdir(mode=0o700)

    def crash_with_running_guest():
        group = unit / RESTART_GROUP
        pidfile = workdir / "concurrent" / RESTART_GROUP / "sentry.pid"
        pid = probe.sentry_pid_in_group(pidfile, group)
        probe.require(pid is not None and "populated 1" in (group / "cgroup.events").read_text().splitlines(),
                      "Expected the live Sentry in the restart fixture cgroup")
        start = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]
        with (state / "crashed").open("x") as marker:
            marker.write(f"{pid} {start}\n")
            marker.flush()
            os.fsync(marker.fileno())
        print("PASS verified the live gVisor guest before crashing the launcher", flush=True)
        os._exit(RESTART_EXIT)

    manager, client_end = socket.socketpair()
    with manager, client_end:
        run_rootless(manager, workdir, runner, time.monotonic_ns() + 3_000_000_000,
                     name=RESTART_GROUP, on_ready=crash_with_running_guest)
    raise SystemExit("The restart fixture exited before verified readiness")


def handoff_directory():
    root = Path(os.environ.get("OMNICHAT_PROBE_HANDOFF", ""))
    probe.require(root.parent == Path("/run") and re.fullmatch(r"omnichat-runner-handoff\.[A-Za-z0-9]{6}", root.name),
                  "Expected a disposable handoff directory")
    info = root.lstat()
    probe.require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o711,
                  "Handoff parent is not protected by root")
    directory = root / "settled"
    require_private(directory)
    return directory


def serve_handoff():
    runner = check_context(inside=False)
    unit = probe.delegated_unit()
    probe.verify_runtime(probe.RUNSC)
    verify_image()
    os.umask(0o077)
    directory = handoff_directory()
    probe.require(not any(directory.iterdir()), "Expected an empty handoff directory")
    manager, client_end = socket.socketpair()
    with manager, client_end, tempfile.TemporaryDirectory(prefix="omnichat-gvisor-fixtures-", dir="/tmp") as work:
        result = run_rootless(manager, Path(work), runner, time.monotonic_ns() + 3_000_000_000)
    probe.require(result is not None, "Handoff fixture was not admitted")
    status, output, cancelled = result
    lines = output.decode().splitlines()
    probe.require(status == 0 and not cancelled and len(lines) == 2
                  and lines[0].startswith("alpha cgroup empty") and lines[1] == EXPECTED_OUTPUT
                  and not (unit / "alpha").exists() and not Path(work).exists(),
                  "Handoff fixture did not finish and clean up normally")
    # Publish only after both the cgroup and private bundle are gone.
    with (directory / HANDOFF_ID).open("xb") as marker:
        os.fsync(marker.fileno())
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    print(f"PASS gVisor returned {lines[1]} and published settlement after cleanup", flush=True)


@contextmanager
def fixture_client():
    import secrets

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        deadline = time.monotonic() + 15
        while True:
            try:
                connection.connect(str(SOCKET_PATH))
                break
            except (FileNotFoundError, ConnectionRefusedError, PermissionError):
                if time.monotonic() >= deadline:
                    raise SystemExit("Runner socket never became reachable")
                time.sleep(0.05)
        _, peer, _ = struct.unpack("=iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        probe.require(peer == pwd.getpwnam(probe.RUNNER_NAME).pw_uid != 0, "Unexpected runner socket owner")
        run_id = secrets.token_hex(16)
        request = json.dumps({"op": "run", "profile": "python-fixture", "run_id": run_id,
                              "admit_before_ns": time.monotonic_ns() + 3_000_000_000}).encode()
        connection.settimeout(2)
        connection.sendall(struct.pack("!I", len(request)) + request)
        yield connection, run_id


def expect_reply(connection, expected):
    deadline = time.monotonic() + 30
    try:
        size, = struct.unpack("!I", fixture_ipc._read_exact(connection, 4, deadline))
        probe.require(0 < size <= 1024, "Invalid runner reply size")
        reply = json.loads(fixture_ipc._read_exact(connection, size, deadline))
    except (ValueError, TimeoutError, ConnectionResetError):
        raise SystemExit("No complete reply from the Python fixture. See the runner log.") from None
    probe.require(reply == expected, "Unexpected runner reply")


def client(hold=False):
    with fixture_client() as (alpha, alpha_id):
        if not hold:
            expect_reply(alpha, {"run_id": alpha_id, "status": "ok", "stdout": EXPECTED_OUTPUT})
            print(f"PASS Unix socket returned verified gVisor Python stdout: {EXPECTED_OUTPUT}", flush=True)
            return
        with fixture_client() as (beta, beta_id):
            expect_reply(alpha, {"run_id": alpha_id, "status": "ready"})
            expect_reply(beta, {"run_id": beta_id, "status": "ready"})
            alpha.close()
            print("PASS both guests reported readiness before the alpha client disconnected", flush=True)
            expect_reply(beta, {"run_id": beta_id, "status": "ok", "stdout": EXPECTED_OUTPUT})
            print(f"PASS beta returned {EXPECTED_OUTPUT} after the alpha disconnect", flush=True)


def load_lab_module(name, *, runner_mode):
    source = LAB / f"{name}.py"
    owner = LAB.stat().st_uid
    if source.is_symlink() or not source.is_file() or source.stat().st_uid != owner:
        raise SystemExit(f"Invalid staged module: {source.name}")
    if runner_mode and (owner == os.geteuid() or os.access(LAB, os.W_OK) or os.access(source, os.W_OK)):
        raise SystemExit(f"Stage read-only lab files: {source.name}")
    spec = importlib.util.spec_from_file_location(f"_omnichat_lab_{name}", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    if not sys.flags.isolated:
        raise SystemExit("Start the socket probe with python3 -I")
    args = sys.argv[1:]
    runner_mode = args not in (["--stage-image"], ["--client"], ["--client", "--disconnect"])
    global fixture_ipc, gvisor_lifecycle, probe
    fixture_ipc = load_lab_module("fixture_ipc", runner_mode=runner_mode)
    gvisor_lifecycle = load_lab_module("gvisor_lifecycle", runner_mode=runner_mode)
    probe = load_lab_module("probe", runner_mode=runner_mode)

    if args == ["--stage-image"]:
        probe.require(os.geteuid() == LAB.stat().st_uid != 0, "Only the lab operator can stage the image")
        stage_image()
    elif args in (["--client"], ["--client", "--disconnect"]):
        client(hold=len(args) == 2)
    elif args in (["--serve"], ["--serve", "--disconnect"]):
        serve(hold=len(args) == 2)
    elif args in (["--serve", "--external-client"], ["--serve", "--external-hold"]):
        serve(hold=args[1] == "--external-hold", external=True)
    elif args == ["--serve", "--restart"]:
        serve_restart()
    elif args == ["--serve", "--handoff"]:
        serve_handoff()
    elif (len(args) == 4 and args[0] in {"--inside", "--launch"}
          and (args[2] in probe.FIXTURES and args[3] in {"quick", "hold"}
               or args[2:] == [RESTART_GROUP, "hold"])):
        check_context(inside=True)
        function = run_inside if args[0] == "--inside" else launch
        function(Path(args[1]), args[2], args[3] == "hold")
    else:
        raise SystemExit("Unknown fixed socket probe mode")


if __name__ == "__main__":
    main()
