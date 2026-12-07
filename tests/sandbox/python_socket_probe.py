"""One-shot gVisor test. The socket accepts only the fixed arithmetic fixture."""

import ctypes
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import selectors
import shutil
import socket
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
PR_SET_CHILD_SUBREAPER = 36
FIXTURE_SOURCE = """\
import os

with open("/proc/gvisor/kernel_is_gvisor", "rb"):
    pass
assert os.geteuid() == os.getegid() == 65534
assert not os.path.exists("/dev/nvidiactl")
assert not os.path.exists("/home")
with open("/proc/self/status") as status:
    caps = next(line for line in status if line.startswith("CapEff:"))
    assert int(caps.split()[1], 16) == 0
print(sum(i * i for i in range(1, 11)))
"""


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


def python_spec(workdir):
    # Keep the read-only root, namespace set, non-root credentials and tmpfs
    # from the BusyBox probe. No interpreter options come from the socket.
    config = probe.fixture_spec(workdir, "alpha", 30001)
    config["process"]["args"] = ["/usr/bin/python3.12", "-I", "-B", "-S", "/fixture.py"]
    config["process"]["env"] = ["LC_ALL=C"]
    return config


class FixtureCancelled(Exception):
    pass


def reject_cancelled(cancel_path):
    if cancel_path.exists():
        raise FixtureCancelled("Python fixture client disconnected")


def adopt_detached_sentry():
    libc = ctypes.CDLL(None, use_errno=True)
    zero = ctypes.c_ulong(0)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, ctypes.c_ulong(1), zero, zero, zero) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def wait_for_sentry(pid, cancel_path):
    deadline = time.monotonic() + RUN_SECONDS
    while time.monotonic() < deadline:
        reject_cancelled(cancel_path)
        finished_pid, status = os.waitpid(pid, os.WNOHANG)
        if finished_pid == pid:
            code = os.waitstatus_to_exitcode(status)
            probe.require(code == 0, f"Sentry exited with status {code}")
            return
        time.sleep(0.02)
    raise SystemExit("Sentry exit deadline expired")


def run_lifecycle(workdir, bundle, group):
    cancel_path = workdir.parent / CANCEL_NAME
    runtime = probe.runtime_command(workdir)
    pidfile = bundle / "sentry.pid"
    reject_cancelled(cancel_path)
    # A separate runsc wait can lose the status if a short guest exits before
    # it connects. The pinned runtime's boot process exits with the workload.
    adopt_detached_sentry()
    subprocess.run([*runtime, "create", "--bundle", str(bundle), "--pid-file", str(pidfile), "alpha"],
                   stdin=subprocess.DEVNULL, check=True, timeout=RUN_SECONDS)
    pid = probe.sentry_pid_in_group(pidfile, group)
    probe.require(pid is not None, "No Sentry verified before Python start")
    try:
        exited, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        raise SystemExit("Launcher did not adopt the verified Sentry") from None
    probe.require(exited == 0, "Sentry exited before Python start")
    probe.check_limits(group, probe.RUN_LIMITS)
    reject_cancelled(cancel_path)
    subprocess.run([*runtime, "start", "alpha"], stdin=subprocess.DEVNULL, check=True, timeout=RUN_SECONDS)
    wait_for_sentry(pid, cancel_path)


def launch(workdir):
    probe.verify_workdir(workdir.parent)
    probe.require(workdir.name == "concurrent" and workdir.is_dir() and not workdir.is_symlink()
                  and workdir.stat().st_uid == os.geteuid(), "Unexpected Python fixture directory")
    group = probe.delegated_unit() / "alpha"
    probe.check_limits(group, probe.RUN_LIMITS)
    (group / "cgroup.procs").write_text("0\n")
    probe.require(probe.current_cgroup() == group, "Python launcher did not enter its bounded cgroup")
    probe.verify_runtime(probe.RUNSC)
    verify_image()

    bundle = workdir / "alpha"
    bundle.mkdir(mode=0o700)
    root = bundle / "rootfs"
    for relative in IMAGE_FILES:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(IMAGE / relative, target)
        target.chmod((IMAGE / relative).stat().st_mode & 0o555)
    for name in ("proc", "tmp", "dev"):
        (root / name).mkdir()
    script = root / "fixture.py"
    script.write_text(FIXTURE_SOURCE)
    script.chmod(0o444)
    # The runner's private umask applies to staging, not to the guest's
    # read-only root. Only the guest tree needs traversal by UID 65534.
    for path in root.rglob("*"):
        if path.is_dir():
            path.chmod(0o755)
    root.chmod(0o755)
    (bundle / "config.json").write_text(json.dumps(python_spec(workdir)))
    run_lifecycle(workdir, bundle, group)


def read_pipes(process, seconds, *, limit=OUTPUT_LIMIT, on_tick=None):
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


def collect_output(process, cancel_path):
    stdout, stderr = read_pipes(process, RUN_SECONDS, limit=OUTPUT_LIMIT,
                                on_tick=lambda: reject_cancelled(cancel_path))
    reject_cancelled(cancel_path)
    if process.returncode != 0:
        # This is local lab output from a fixed script, never model code.
        tail = stderr[-DIAGNOSTIC_LIMIT:].decode("utf-8", errors="replace")
        tail = "".join(char for char in tail if char.isprintable() or char in "\n\t").strip()
        raise SystemExit(f"Python fixture exited with status {process.returncode}"
                         + (f"\n{tail}" if tail else " (no stderr)"))
    return stdout


def run_inside(workdir):
    probe.verify_workdir(workdir)
    unit = probe.delegated_unit()
    (unit / "cgroup.subtree_control").write_text("+cpu +memory +pids\n")
    probe.require({"cpu", "memory", "pids"} <= set((unit / "cgroup.subtree_control").read_text().split()),
                  "Required controllers are not enabled in the delegated subtree")
    scenario = workdir / "concurrent"
    scenario.mkdir(mode=0o700)
    group = probe.allocate_group(unit, "alpha")
    process = None
    fixture_error = None
    cancelled = False
    cancel_path = workdir / CANCEL_NAME
    try:
        reject_cancelled(cancel_path)
        process = subprocess.Popen(
            [*probe.PYTHON, SCRIPT, "--launch", scenario],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        result = collect_output(process, cancel_path)
        probe.require(result == (EXPECTED_OUTPUT + "\n").encode(), "Unexpected Python fixture stdout")
    except FixtureCancelled:
        cancelled = True
    except BaseException as error:
        fixture_error = error
        raise
    finally:
        try:
            probe.cleanup_fixture(scenario, "alpha", group, process, drain=False)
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
        sys.stdout.buffer.write(result)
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


def run_rootless(connection, workdir, runner, admit_before_ns):
    cancel_path = workdir / CANCEL_NAME
    connection.setblocking(False)
    watch_client(connection, cancel_path)
    if cancel_path.exists():
        return None
    probe.require(time.monotonic_ns() < admit_before_ns, "Fixture admission expired")
    process = subprocess.Popen(
        ["/usr/bin/rootlesskit", f"--state-dir={workdir}/namespace", "--",
         *probe.PYTHON, SCRIPT, "--inside", workdir],
        env={"PATH": "/usr/bin:/bin", "HOME": runner.pw_dir, "LC_ALL": "C"},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
    )
    try:
        output, _ = read_pipes(process, SUPERVISOR_SECONDS, on_tick=lambda: watch_client(connection, cancel_path))
    except BaseException:
        cancel_path.touch()
        # Give the inner supervisor a bounded chance to reap and clean its
        # cgroup. The enclosing systemd unit stops the full tree if it stalls.
        process.wait(timeout=3)
        raise
    finally:
        process.stdout.close()
    return process.returncode, output, cancel_path.exists()


def serve():
    runner = check_context(inside=False)
    probe.delegated_unit()
    probe.verify_runtime(probe.RUNSC)
    verify_image()
    app_uid = LAB.stat().st_uid
    probe.require(app_uid > 0 and app_uid != runner.pw_uid, "Expected a separate non-root lab operator")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        os.umask(0o077)
        listener.bind(str(SOCKET_PATH))
        subprocess.run(["/usr/bin/setfacl", "-m", f"u:{app_uid}:rw", "--", SOCKET_PATH],
                       check=True, stdin=subprocess.DEVNULL, timeout=2)
        listener.listen(1)
        listener.settimeout(15)
        print("PASS runner verified runtime, image and host limits", flush=True)
        connection, _ = listener.accept()
        with connection:
            request = fixture_ipc.read_fixture_request(connection, app_uid=app_uid)
            with tempfile.TemporaryDirectory(prefix="omnichat-gvisor-fixtures-", dir="/tmp") as workdir:
                result = run_rootless(connection, Path(workdir), runner, request.admit_before_ns)
            if result is None:
                print("Client disconnected before fixture admission", flush=True)
                return
            status, output, cancelled = result
            lines = output.decode().splitlines()
            if status != 0:
                if lines and lines[0].startswith("alpha cgroup empty"):
                    print(lines[0], flush=True)
                raise SystemExit(f"Python fixture failed in the runner (status {status})")
            expected = {EXPECTED_OUTPUT, "cancelled"} if cancelled else {EXPECTED_OUTPUT}
            probe.require(len(lines) == 2 and lines[0].startswith("alpha cgroup empty")
                          and lines[1] in expected, "Unexpected fixture result or teardown")
            print(lines[0], flush=True)
            if cancelled:
                print("Client disconnected. Fixture teardown confirmed.", flush=True)
                return
            response = json.dumps({"run_id": request.run_id, "status": "ok", "stdout": lines[1]}).encode()
            connection.settimeout(1)
            connection.sendall(struct.pack("!I", len(response)) + response)


def client():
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
        deadline = time.monotonic() + 30
        try:
            size, = struct.unpack("!I", fixture_ipc._read_exact(connection, 4, deadline))
            probe.require(0 < size <= 1024, "Invalid runner reply size")
            reply = json.loads(fixture_ipc._read_exact(connection, size, deadline))
        except (ValueError, TimeoutError, ConnectionResetError):
            raise SystemExit("No complete reply from the Python fixture. See the runner log.") from None
        probe.require(reply == {"run_id": run_id, "status": "ok", "stdout": EXPECTED_OUTPUT},
                      "Unexpected runner reply")
        print(f"PASS Unix socket returned verified gVisor Python stdout: {reply['stdout']}", flush=True)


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
    runner_mode = args not in (["--stage-image"], ["--client"])
    global fixture_ipc, probe
    fixture_ipc = load_lab_module("fixture_ipc", runner_mode=runner_mode)
    probe = load_lab_module("probe", runner_mode=runner_mode)

    if args == ["--stage-image"]:
        probe.require(os.geteuid() == LAB.stat().st_uid != 0, "Only the lab operator can stage the image")
        stage_image()
    elif args == ["--client"]:
        client()
    elif args == ["--serve"]:
        serve()
    elif len(args) == 2 and args[0] in {"--inside", "--launch"}:
        check_context(inside=True)
        function = run_inside if args[0] == "--inside" else launch
        function(Path(args[1]))
    else:
        raise SystemExit("Unknown fixed socket probe mode")


if __name__ == "__main__":
    main()
