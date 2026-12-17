"""Observe the fixed gVisor profiles under their separate subordinate identities."""

import os
from pathlib import Path
import pwd
import select
import socket
import subprocess
import sys
import tempfile
import time

from runner import launcher, recovery
from runner.profiles import mp3 as mp3_profile
from runner.sandbox import bundle, gvisor_lifecycle, nested_runtime
import runtime_identity


CGROUPS = Path("/sys/fs/cgroup")
LIMITS = {"memory.max": "167772160", "memory.swap.max": "0", "pids.max": "56", "cpu.max": "25000 100000"}
UNIT_LIMITS = {"memory.max": "402653184", "memory.swap.max": "0", "pids.max": "128", "cpu.max": "50000 100000"}
ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}
ISOLATION_OBSERVED = b"Verified sealed runtime root, private procfs and IPC\n"
PILOT_CODE = """\
import _socket
import math
import os

assert {name for _, name in _socket.if_nameindex()} <= {"lo"}
assert not os.path.exists('/etc/resolv.conf')
# UDP connect only checks routes. No packets are sent.
for family, address in ((_socket.AF_INET, ('192.0.2.1', 53)),
                        (_socket.AF_INET6, ('2001:db8::1', 53, 0, 0))):
    try:
        sock = _socket.socket(family, _socket.SOCK_DGRAM)
        try:
            sock.connect(address)
        finally:
            sock.close()
    except OSError:
        pass
    else:
        raise AssertionError('The offline guest has a non-loopback route')
assert math.isqrt(81) == 9
print(sum(n*n for n in range(1, 1001)))
"""


def nested(stage, group, outer_mount, outer_pid, supervisor_id, profile, run_id):
    assert os.geteuid() == os.getegid() == 0
    assert Path("/proc/self/cgroup").read_text().strip() == f"0::/{group.relative_to(CGROUPS)}"
    uid, gid = supervisor_id
    name = pwd.getpwuid(uid).pw_name
    nested_runtime.verify_outer_map("uid", name, uid, {0})
    nested_runtime.verify_outer_map("gid", name, gid, {0})
    mp3 = stage / "fixture/input.mp3" if profile == "mp3" else None
    code = stage / "pilot.py" if profile == "pilot" else None
    expected = 32769 if mp3 else 1
    outer_uid, outer_gid = (int(Path(f"/proc/self/{kind}_map").read_text().splitlines()[1].split()[1])
                            for kind in ("uid", "gid"))
    verify = nested_runtime.verify_runtime_members
    create = gvisor_lifecycle.create_checked
    outer_ipc = os.readlink("/proc/self/ns/ipc")
    outer_proc = Path("/proc").stat().st_dev
    assert (stage / "host-socket").is_socket()
    outside_mounts = {path: path.stat().st_dev for path in (Path("/"), Path("/proc"))}

    def observe_isolation(*args):
        assert os.readlink("/proc/self/ns/pid") != outer_pid
        assert os.readlink("/proc/self") == str(os.getpid())
        assert Path("/proc").stat().st_dev != outer_proc
        assert os.readlink("/proc/self/ns/ipc") != outer_ipc
        sealed = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
        assert Path("/").stat().st_dev != outside_mounts[Path("/")]
        assert os.statvfs("/").f_flag & sealed == sealed
        assert os.statvfs("/proc/sys").f_flag & sealed == sealed
        assert set(os.listdir("/")) == {"dev", "job", "proc", "run", "runtime", "tmp"}
        temp = os.statvfs("/tmp")
        assert temp.f_flag & sealed == sealed & ~os.ST_RDONLY
        assert temp.f_frsize * temp.f_blocks == 2 * 1024 * 1024
        assert not (stage / "host-socket").exists()
        assert not any(Path(path).exists() for path in ("/.old", "/home", "/sys", "/var"))
        assert not any(list(Path(path).iterdir()) for path in ("/run", "/dev/shm", "/dev/mqueue"))
        print(ISOLATION_OBSERVED.decode().rstrip(), flush=True)
        return create(*args)

    def observe(group, sentry, owner, *, executable=None):
        assert owner == expected
        assert (executable is not None) == (profile == "pilot")
        verify(group, sentry, owner, executable=executable)
        # Observe the actual host credentials before even a short guest can exit.
        print(f"Verified for observation {outer_uid + owner - 1} {outer_gid + owner - 1}", flush=True)
        deadline = time.monotonic() + 3
        while not (stage / f"observed-{profile}").is_file():
            if time.monotonic() >= deadline:
                raise RuntimeError("Host observer did not confirm the runtime identity")
            time.sleep(.025)

    nested_runtime.verify_runtime_members = observe
    gvisor_lifecycle.create_checked = observe_isolation
    limits = launcher._PYTHON_LIMITS if code is not None else LIMITS
    nested_runtime.run(stage / "assets", group, run_id, limits, outer_mount,
                       (stage / "supervisor-only",), lambda: None, launcher_pid_ns=outer_pid, mp3=mp3, code=code)


def check_profile(stage, unit, relative, profile, run_id):
    group = unit / f"run-{run_id}"
    group.mkdir(mode=0o700)
    limits = launcher._PYTHON_LIMITS if profile == "pilot" else LIMITS
    try:
        for name, value in limits.items():
            (group / name).write_text(value + "\n")
        gvisor_lifecycle._check_limits(group, limits)
        def attach():
            (group / "cgroup.procs").write_text("0\n")

        argv = ["/usr/bin/rootlesskit", f"--state-dir={stage / profile}", "--pidns", "--", "/usr/bin/python3", "-I", "-B",
                sys.argv[0], "nested", str(group), os.readlink("/proc/self/ns/mnt"), os.readlink("/proc/self/ns/pid"),
                str(os.geteuid()), str(os.getegid()), profile, run_id]
        with tempfile.TemporaryFile(dir=stage) as stderr:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr,
                                       preexec_fn=attach, env=ENV)
            try:
                observed = None
                isolation_seen = False
                result = bytearray()
                deadline = time.monotonic() + 14
                while time.monotonic() < deadline:
                    if not select.select([process.stdout], [], [], 0.1)[0]:
                        if process.poll() is not None:
                            break
                        continue
                    line = process.stdout.readline(1024)
                    if not line:
                        break
                    if line == ISOLATION_OBSERVED:
                        isolation_seen = True
                    elif line.startswith(b"Verified for observation "):
                        uid, gid = map(int, line.split()[-2:])
                        assert uid not in {0, os.geteuid()} and gid not in {0, os.getegid()}
                        runtime_identity.UNIT_PATH = "/" + relative
                        identities = runtime_identity.inspect_runtime_identity(run_id)
                        sentry_uid, sentry_gid = (uid + 32767, gid + 32767) if profile == "pilot" else (uid, gid)
                        assert identities == {"sentry": {sentry_uid}, "gofer": {uid}}, identities
                        members = gvisor_lifecycle.runtime_members(group)
                        assert members and all(member.gids == ((sentry_gid if member.role == "sentry" else gid),) * 4
                                               for member in members)
                        gvisor_lifecycle._check_limits(group, limits)
                        observed = (uid, gid)
                        (stage / f"observed-{profile}").touch(exist_ok=False)
                    else:
                        result.extend(line)
                        assert len(result) <= 4096
                assert process.wait(timeout=2) == 0 and observed and isolation_seen
                print(f"PASS {profile} worker used a sealed minimal root and could not see the synthetic host socket",
                      flush=True)
                if profile == "mp3":
                    assert mp3_profile.outcome(bytes(result)) == {"status": "ok", "duration_ms": 2400}, result
                    print(f"PASS MP3 used host UID/GID {observed} and returned 2400 ms", flush=True)
                elif profile == "pilot":
                    assert result == b"333833500\n", result
                    print("PASS text Python returned 333833500 with no external routes or DNS configuration", flush=True)
                else:
                    assert result == b"ready\n385\n", result
                    print(f"PASS fixed Python used host UID/GID {observed} and returned 385", flush=True)
                return observed
            except BaseException:
                stderr.seek(0)
                print(stderr.read(20000).decode(errors="replace"), file=sys.stderr, flush=True)
                raise
            finally:
                if process.poll() is None:
                    process.kill()
                process.stdout.close()
    finally:
        recovery.stop_group(group, time.monotonic() + 5)
        print(f"PASS {profile} job cgroup removed", flush=True)


def control(stage):
    cgroup = Path("/proc/self/cgroup").read_text().strip()
    assert cgroup.startswith("0::/") and cgroup.endswith("/omnichat-subuid-runtime-check.service/launcher")
    relative = cgroup[4:].removesuffix("/launcher")
    unit = CGROUPS / relative
    pilot = (stage / "assets" / bundle.PYTHON_LIBS_NAME).is_file()
    gvisor_lifecycle._check_limits(unit, launcher._LAUNCHER_LIMITS if pilot else UNIT_LIMITS)
    assert (unit / "launcher" / "cgroup.procs").read_text().split() == [str(os.getpid())]
    (unit / "cgroup.subtree_control").write_text("+cpu +memory +pids\n")
    canary = stage / "supervisor-only"
    canary.write_text("disposable test data\n")
    canary.chmod(0o600)
    outside_mounts = {path: path.stat().st_dev for path in (Path("/"), Path("/proc"))}
    # Bind an inert pathname in disposable test storage. No host service is contacted.
    with socket.socket(socket.AF_UNIX) as fixture_socket:
        fixture_socket.bind(str(stage / "host-socket"))
    python_uid, python_gid = check_profile(stage, unit, relative, "python", "a" * 32)
    if pilot:
        sample_code = stage / "pilot.py"
        sample_code.write_text(PILOT_CODE)
        sample_code.chmod(0o444)
        assert check_profile(stage, unit, relative, "pilot", "c" * 32) == (python_uid, python_gid)
    if (stage / "assets/ffprobe").is_file():
        fixture = stage / "fixture"
        fixture.mkdir(mode=0o700)
        sample = fixture / "input.mp3"
        sample.write_bytes((bytes.fromhex("fff324c4") + bytes(44)) * 100)
        sample.chmod(0o444)
        mp3_uid, mp3_gid = check_profile(stage, unit, relative, "mp3", "b" * 32)
        assert mp3_uid - python_uid == mp3_gid - python_gid == 32768
        print("PASS Python and MP3 ran under disjoint host UIDs and GIDs", flush=True)
    assert (stage / "host-socket").is_socket()
    assert {path: path.stat().st_dev for path in outside_mounts} == outside_mounts
    print("PASS host mount views outside the job namespaces are unchanged", flush=True)


def main():
    stage = Path(sys.argv[0]).parent
    if sys.argv[1:] == ["control"]:
        control(stage)
    else:
        _, mode, group, outer_mount, outer_pid, uid, gid, profile, run_id = sys.argv
        assert mode == "nested" and (profile, run_id) in {
            ("python", "a" * 32), ("mp3", "b" * 32), ("pilot", "c" * 32),
        }
        nested(stage, Path(group), outer_mount, outer_pid, (int(uid), int(gid)), profile, run_id)
