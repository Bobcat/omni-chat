"""One-shot gVisor test. The socket accepts only the fixed arithmetic fixture."""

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
FIXTURE_SOURCE = """\
import os
import time

with open("/proc/gvisor/kernel_is_gvisor", "rb"):
    pass
assert os.geteuid() == os.getegid() == 65534
assert not os.path.exists("/dev/nvidiactl")
assert not os.path.exists("/home")
with open("/proc/self/status") as status:
    caps = next(line for line in status if line.startswith("CapEff:"))
    assert int(caps.split()[1], 16) == 0
time.sleep(2)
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
    command = [*probe.runtime_command(workdir), "run", "--bundle", str(bundle),
               "--pid-file", str(bundle / "sentry.pid"), "alpha"]
    os.execv(command[0], command)


def collect_output(process, pidfile, group):
    deadline = time.monotonic() + 10
    verified = False
    stdout = bytearray()
    stderr = bytearray()
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ, stdout)
        streams.register(process.stderr, selectors.EVENT_READ, stderr)
        while streams.get_map() or process.poll() is None:
            remaining = deadline - time.monotonic()
            probe.require(remaining > 0, "Python fixture deadline expired")
            if not verified and process.poll() is None:
                verified = probe.sentry_in_group(pidfile, group)
            for key, _ in streams.select(min(0.02, remaining)):
                buffer = key.data
                chunk = os.read(key.fd, min(4096, OUTPUT_LIMIT + 1 - len(buffer)))
                if not chunk:
                    streams.unregister(key.fileobj)
                    continue
                buffer.extend(chunk)
                probe.require(len(buffer) <= OUTPUT_LIMIT, "Python fixture output limit exceeded")
    if process.returncode != 0:
        # This is local lab output from a fixed script, never model code.
        tail = stderr[-DIAGNOSTIC_LIMIT:].decode("utf-8", errors="replace")
        tail = "".join(char for char in tail if char.isprintable() or char in "\n\t").strip()
        raise SystemExit(f"Python fixture exited with status {process.returncode}"
                         + (f"\n{tail}" if tail else " (no stderr)"))
    probe.require(verified, "No Python gVisor process verified in the fixture cgroup")
    return bytes(stdout)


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
    try:
        process = subprocess.Popen(
            [*probe.PYTHON, SCRIPT, "--launch", scenario],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        result = collect_output(process, scenario / "alpha" / "sentry.pid", group)
        probe.require(result == (EXPECTED_OUTPUT + "\n").encode(), "Unexpected Python fixture stdout")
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
                probe.require(time.monotonic_ns() < request.admit_before_ns, "Fixture admission expired")
                result = subprocess.run(
                    ["/usr/bin/rootlesskit", f"--state-dir={workdir}/namespace", "--",
                     *probe.PYTHON, SCRIPT, "--inside", workdir],
                    env={"PATH": "/usr/bin:/bin", "HOME": runner.pw_dir, "LC_ALL": "C"},
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=27,
                )
            lines = result.stdout.decode().splitlines()
            if result.returncode != 0:
                if lines and lines[0].startswith("alpha cgroup empty"):
                    print(lines[0], flush=True)
                raise SystemExit(f"Python fixture failed in the runner (status {result.returncode})")
            probe.require(len(lines) == 2 and lines[0].startswith("alpha cgroup empty")
                          and lines[1] == EXPECTED_OUTPUT, "Unexpected fixture result or teardown")
            print(lines[0], flush=True)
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
