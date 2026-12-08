"""Opt-in gVisor probe on dc2. Run only the fixed BusyBox fixtures."""

import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time


SCRIPT = Path(__file__).resolve()
LAB = SCRIPT.parent
RUNSC = LAB / "runtime" / "runsc"
GVISOR_VERSION = "runsc version release-20261130.0"
RUNTIME_SHA256 = {
    "runsc": "dd4eb307fa9af2954ab8995fdbbfaa52b598b226f5ab30b2bcf33eaa37df58a2",
    "containerd-shim-runsc-v1": "e23567f7629a4fc29522bf7f3ba409f2ea975bbf18458af5c3f6fa6cdfebd6eb",
    "gvisor-bin/checkpointgofer": "c58ec98f1a5a9f553944e1ebe0343b0c0072c8ba3bf710488c4815fff2b95712",
    "gvisor-bin/gvisor-proc-umounter": "b3bbbaef5ddc62084e5febd19d3acca14f3d42b2a25d8552fb40def699467019",
    "gvisor-bin/gvisor_sentry": "68c68456240ae23d8a1ed8cfc38c2036974beab4ad72ee379000c6f0f60ce467",
    "gvisor-bin/gvisor-sentry-prewarmer": "f042cd65806680fd109d18d588c52a97c4f56eb4270d3b2033dce74e6049e672",
    "gvisor-bin/runsc-fd-parking": "03af90d07ea466c10ecc3e3ba839b2a59540959dd3286aea3886917cba850c11",
    "gvisor-bin/runsc-metric-server": "bc7fa9a2340c2727253830dcfbac8443dd91d0dfb900ba856c4b0ddf6eccf532",
    "gvisor-bin/runsc-netgofer": "6c6c315a300d6b0f45ea6878dfc99792d9bb7e90c9d48f4fedc28118f2773211",
}
PYTHON = ("/usr/bin/python3", "-I", "-B")
RUNNER_NAME = "omnichat-runner"
UNIT = "omnichat-gvisor-probe.service"
LAB_LIMITS = {"memory.max": "402653184", "memory.swap.max": "0", "pids.max": "128", "cpu.max": "50000 100000"}
RUN_LIMITS = {"memory.max": "167772160", "memory.swap.max": "0", "pids.max": "56", "cpu.max": "25000 100000"}
FIXTURES = {"alpha", "beta"}
SCENARIOS = {"concurrent", "timeout"}


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def verify_runtime(executable):
    require(executable.is_file() and os.access(executable, os.X_OK), "gVisor unavailable")
    for relative, expected in RUNTIME_SHA256.items():
        path = executable.parent / relative
        require(path.is_file() and not path.is_symlink(), f"Missing or invalid runtime file: {relative}")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        require(digest == expected, f"Unexpected runtime digest: {relative}")
    lines = subprocess.check_output([executable, "--version"], stdin=subprocess.DEVNULL,
                                    text=True, timeout=4).splitlines()
    require(lines and lines[0] == GVISOR_VERSION, "Unexpected gVisor build")
    return lines[0]


def subordinate_ranges(text, runner):
    ranges = []
    for line in text.splitlines():
        owner, _, raw = line.partition(":")
        if owner in {runner.pw_name, str(runner.pw_uid)}:
            start, count = map(int, raw.split(":"))
            require(start > 0 and count > 0, "Invalid subordinate range")
            ranges.append((start, start + count))
    return ranges


def has_root_mapping(text, expected_id, ranges):
    rows = [tuple(map(int, row.split())) for row in text.splitlines()]
    return (expected_id > 0 and len(rows) > 1 and rows[0] == (0, expected_id, 1)
            and all(len(row) == 3 for row in rows)
            and all(inside > 0 and host > 0 and count > 0
                    and any(lo <= host and host + count <= hi for lo, hi in ranges)
                    for inside, host, count in rows[1:]))


def verify_inner_runner(runner):
    require(os.geteuid() == 0 and os.getegid() == 0, "Not inside the runner's user namespace")
    for kind, mapped in (("uid", runner.pw_uid), ("gid", runner.pw_gid)):
        text = Path(f"/proc/self/{kind}_map").read_text()
        ranges = subordinate_ranges(Path(f"/etc/sub{kind}").read_text(), runner)
        require(has_root_mapping(text, mapped, ranges), f"Invalid host {kind} mapping: {text.strip()}")


def verify_operator_files():
    paths = [LAB, SCRIPT, LAB / "host-net.txt", RUNSC.parent, RUNSC.parent / "gvisor-bin"]
    paths.extend(RUNSC.parent / relative for relative in RUNTIME_SHA256)
    for path in paths:
        require(not path.is_symlink() and path.exists() and path.stat().st_uid != os.geteuid()
                and not os.access(path, os.W_OK),
                f"Stage operator-owned read-only lab files: {path.name}")


def verify_workdir(workdir):
    require(workdir.parent == Path("/tmp") and
            re.fullmatch(r"omnichat-gvisor-fixtures-[A-Za-z0-9_]+", workdir.name) is not None,
            "Not a lab fixture directory")
    require(workdir.is_dir() and not workdir.is_symlink() and workdir.stat().st_uid == os.geteuid()
            and workdir.stat().st_mode & 0o777 == 0o700, "Fixture directory is not private")


def current_cgroup():
    path = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1]
    return Path("/sys/fs/cgroup" + path)


def delegated_unit():
    launcher = current_cgroup()
    unit = launcher.parent
    require(launcher.name == "launcher" and unit.name == UNIT, "Run under the delegated lab unit")
    require(unit.stat().st_uid == os.geteuid(), "Lab cgroup is not owned by the launcher")
    check_limits(unit, LAB_LIMITS)
    require(not any(os.access(unit / controller, os.W_OK) for controller in LAB_LIMITS),
            "The launcher can change the unit's hard limits")
    return unit


def check_limits(group, settings):
    for controller, expected in settings.items():
        require((group / controller).read_text().strip() == expected,
                f"Unexpected {controller} in {group.name}")


def allocate_group(unit, name, *, allowed=FIXTURES):
    require(name in allowed, "Unexpected fixture name")
    group = unit / name
    group.mkdir()
    try:
        for controller, value in RUN_LIMITS.items():
            (group / controller).write_text(value + "\n")
        check_limits(group, RUN_LIMITS)
    except BaseException:
        group.rmdir()
        raise
    return group


def runtime_command(workdir):
    # The launcher sets and verifies Linux cgroup caps before invoking runsc.
    # Do not let runsc attempt kernel writes to the systemd-owned ancestors.
    return [str(RUNSC), f"--root={workdir / 'state'}", "--network=none",
            "--platform=systrap", "--gvisor-marker-file", "--ignore-cgroups"]


def enter_group_and_launch(workdir, name, port):
    verify_workdir(workdir.parent)
    require(workdir.name in SCENARIOS and workdir.is_dir() and not workdir.is_symlink()
            and workdir.stat().st_uid == os.geteuid(), "Unexpected fixture scenario")
    require(name in FIXTURES and 1024 <= port <= 65535, "Unexpected fixture input")
    group = delegated_unit() / name
    check_limits(group, RUN_LIMITS)
    (group / "cgroup.procs").write_text("0\n")
    require(current_cgroup() == group, "Launcher did not enter its bounded cgroup")
    verify_runtime(RUNSC)
    bundle = prepare_bundle(workdir, name, port)
    run = [*runtime_command(workdir), "run", "--bundle", str(bundle),
           "--pid-file", str(bundle / "sentry.pid"), name]
    os.execv(run[0], run)


def sentry_pid_in_group(pidfile, group):
    if not pidfile.is_file():
        return None
    contents = pidfile.read_text().strip()
    if not contents.isdecimal() or int(contents) <= 1:
        return None
    proc_cgroup = (Path("/proc") / contents / "cgroup").read_text()
    relative = "/".join(group.relative_to("/sys/fs/cgroup").parts)
    require(proc_cgroup.strip() == f"0::/{relative}", f"{group.name}: gVisor process outside its cgroup")
    return int(contents)


def verify_sentry_group(process, pidfile, group):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if process.poll() is not None:
            _, stderr = process.communicate()
            raise SystemExit(f"{group.name}: stopped before inspection: {stderr[-2500:]}")
        if sentry_pid_in_group(pidfile, group) is not None:
            return
        time.sleep(0.02)
    raise SystemExit(f"{group.name}: no gVisor process to inspect")


def fixture_spec(workdir, name, port):
    require(name in FIXTURES and workdir.name in SCENARIOS and 1024 <= port <= 65535,
            "Unexpected fixture input")
    peer_name, = FIXTURES - {name}
    expect_timeout = workdir.name == "timeout" and name == "alpha"
    fixture = f"""
set -eu
bb=/bin/busybox
test -r /proc/gvisor/kernel_is_gvisor
$bb sleep {20 if expect_timeout else (5 if workdir.name == "timeout" else 3)}
test "$($bb id -u)" = 65534
$bb grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
test "$($bb cat /input/{name})" = '{name}'
test ! -e '/input/{peer_name}'
test ! -e '{workdir}/host-only'
test ! -e /dev/nvidiactl
if $bb touch /write/forbidden 2>/dev/null; then exit 31; fi
if $bb touch /input/{name} 2>/dev/null; then exit 32; fi
printf ok >/tmp/probe
test "$($bb cat /tmp/probe)" = ok
if $bb dd if=/dev/zero of=/tmp/fill bs=4096 count=128 2>/dev/null; then exit 33; fi
if printf probe | $bb nc -w 1 127.0.0.1 {port}; then exit 34; fi
printf 'PASS {name}\n'
$bb cat /proc/version
"""
    return {
        "ociVersion": "1.1.0",
        "root": {"path": "rootfs", "readonly": True},
        "process": {
            "terminal": False,
            "user": {"uid": 65534, "gid": 65534},
            "args": ["/bin/busybox", "sh", "-c", fixture],
            "cwd": "/",
            "env": ["PATH=/bin", "LC_ALL=C"],
            "capabilities": {key: [] for key in ("bounding", "effective", "inheritable", "permitted", "ambient")},
            "noNewPrivileges": True,
        },
        "mounts": [
            {"destination": "/proc", "type": "proc", "source": "proc", "options": ["nosuid", "nodev", "noexec"]},
            {"destination": "/tmp", "type": "tmpfs", "source": "tmpfs", "options": ["size=256k", "mode=1777", "nosuid", "nodev", "noexec"]},
        ],
        "linux": {"namespaces": [{"type": kind} for kind in ("pid", "network", "ipc", "uts", "mount")]},
    }


def prepare_bundle(workdir, name, port):
    config = fixture_spec(workdir, name, port)
    bundle = workdir / name
    bundle.mkdir(mode=0o700)
    root = bundle / "rootfs"
    for subdir in ("bin", "proc", "tmp", "input", "write", "dev"):
        (root / subdir).mkdir(parents=True)
    (root / "write").chmod(0o777)
    shutil.copyfile("/usr/bin/busybox", root / "bin" / "busybox")
    (root / "bin" / "busybox").chmod(0o555)
    (root / "input" / name).write_text(name + "\n")
    (root / "input" / name).chmod(0o666)
    (bundle / "config.json").write_text(json.dumps(config))
    return bundle


def cleanup_fixture(workdir, name, group, process, *, drain=True):
    # The launcher may not have entered the run cgroup or registered with runsc
    # yet. Stop and reap it first so it cannot start a sandbox after the sweep.
    try:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=4)
    finally:
        (group / "cgroup.kill").write_text("1\n")

    deadline = time.monotonic() + 1
    while "populated 0" not in (group / "cgroup.events").read_text().splitlines():
        require(time.monotonic() < deadline, f"{name}: processes remain in the fixture cgroup")
        time.sleep(0.02)
    if process is not None and drain:
        process.communicate(timeout=4)

    peaks = []
    for metric in ("memory.peak", "pids.peak"):
        path = group / metric
        if path.is_file():
            peaks.append(f"{metric}={path.read_text().strip()}")
    print(f"{name} cgroup empty" + (f" ({', '.join(peaks)})" if peaks else ""), flush=True)

    cleanup = subprocess.run(
        [*runtime_command(workdir), "delete", "--force", name], stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=5,
    )
    require(cleanup.returncode == 0,
            f"{name}: runtime state cleanup could not be confirmed: {cleanup.stderr[-2000:]}")
    group.rmdir()


def run_fixture(workdir, name, port, barrier, stopped):
    bundle = workdir / name
    expect_timeout = workdir.name == "timeout" and name == "alpha"
    group = allocate_group(delegated_unit(), name)
    process = None
    timed_out = False
    fixture_error = None
    try:
        process = subprocess.Popen(
            [*PYTHON, SCRIPT, "--launch", workdir, name, str(port)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        verify_sentry_group(process, bundle / "sentry.pid", group)
        barrier.wait(timeout=8)
        verify_sentry_group(process, bundle / "sentry.pid", group)
        try:
            stdout, stderr = process.communicate(timeout=0.4 if expect_timeout else 10)
        except subprocess.TimeoutExpired:
            require(expect_timeout, f"{name}: unexpected timeout")
            timed_out = True
        else:
            require(not expect_timeout, f"{name}: timeout fixture finished early")
            require(process.returncode == 0, f"{name}: {stderr[-2500:]}")
            lines = stdout.splitlines()
            require(lines and lines[0] == f"PASS {name}", f"{name}: fixture did not finish")
            require(len(lines) == 2 and lines[1] != Path("/proc/version").read_text().strip(),
                    f"{name}: sandbox kernel signature not distinct from host")
            require(workdir.name != "timeout" or stopped.is_set(),
                    "Sibling finished before the timeout cleanup was confirmed")
            root = bundle / "rootfs"
            require(not (root / "write" / "forbidden").exists(), "Fixture changed the read-only root")
            require((root / "input" / name).read_bytes() == (name + "\n").encode(),
                    "Fixture changed the read-only input")
            print(f"{lines[0]} with separate verified cgroup ({lines[1]})", flush=True)
    except BaseException as error:
        fixture_error = error
        raise
    finally:
        try:
            cleanup_fixture(workdir, name, group, process)
        except BaseException:
            if fixture_error is not None:
                # SystemExit does not print the chained fixture error.
                print(f"{name}: fixture failed before cleanup: {fixture_error}", file=sys.stderr, flush=True)
            raise
    if timed_out:
        stopped.set()
        print(f"PASS {name}: timeout stopped gVisor and emptied its cgroup", flush=True)


def fixtures(workdir):
    verify_workdir(workdir)
    print("PASS namespace UID and GID 0 map to omnichat-runner, not host root", flush=True)
    try:
        verify_runtime(workdir / "missing-runsc")
    except SystemExit as error:
        require(str(error) == "gVisor unavailable", str(error))
        print("PASS runtime check refuses a missing path", flush=True)
    else:
        raise SystemExit("Missing runtime was accepted")
    unit = delegated_unit()
    (unit / "cgroup.subtree_control").write_text("+cpu +memory +pids\n")
    require({"cpu", "memory", "pids"} <= set((unit / "cgroup.subtree_control").read_text().split()),
            "Required controllers are not enabled in the delegated subtree")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        port = listener.getsockname()[1]
        for scenario in ("concurrent", "timeout"):
            round_dir = workdir / scenario
            round_dir.mkdir(mode=0o700)
            (round_dir / "host-only").write_text("synthetic host-only fixture\n")
            barrier = threading.Barrier(2)
            stopped = threading.Event()
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = [
                    pool.submit(run_fixture, round_dir, name, port, barrier, stopped)
                    for name in sorted(FIXTURES)
                ]
                for result in results:
                    result.result()
            listener.setblocking(False)
            try:
                peer, _ = listener.accept()
            except BlockingIOError:
                continue
            peer.close()
            raise SystemExit("A sandbox reached the outer loopback listener")
    print("PASS runtime fixture suite including concurrent calls and timeout cleanup", flush=True)


def main():
    require(sys.flags.isolated, "Start the probe with python3 -I")
    runner = pwd.getpwnam(RUNNER_NAME)
    if len(sys.argv) != 1:
        verify_inner_runner(runner)
    else:
        require(os.geteuid() == runner.pw_uid and os.getegid() == runner.pw_gid
                and runner.pw_uid != 0, "Start as omnichat-runner, not root")
        require(set(os.getgroups()) <= {runner.pw_gid}, "Unexpected runner group")
        verify_operator_files()
    require(os.readlink("/proc/self/ns/net") != (LAB / "host-net.txt").read_text().strip(),
            "The lab must run in a private network namespace")
    require({name for _, name in socket.if_nameindex()} == {"lo"}, "Unexpected lab network interface")
    if len(sys.argv) == 5 and sys.argv[1] == "--launch":
        enter_group_and_launch(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--inside":
        fixtures(Path(sys.argv[2]))
        return
    require(len(sys.argv) == 1, "Unknown probe mode")
    delegated_unit()
    print(f"PASS separate account and private network: {verify_runtime(RUNSC)}", flush=True)
    print("PASS host lab caps: 384 MiB RAM, zero swap, 128 processes, half a CPU", flush=True)

    with tempfile.TemporaryDirectory(prefix="omnichat-gvisor-fixtures-", dir="/tmp") as workdir:
        result = subprocess.run(
            ["/usr/bin/rootlesskit", f"--state-dir={workdir}/namespace", "--",
             *PYTHON, SCRIPT, "--inside", workdir],
            env={"PATH": "/usr/bin:/bin", "HOME": runner.pw_dir, "LC_ALL": "C"},
            stdin=subprocess.DEVNULL, timeout=38,
        )
        raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
