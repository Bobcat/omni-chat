"""Disposable fixed gVisor job under a nested subordinate UID."""

import os
from pathlib import Path
import pwd
import select
import subprocess
import sys
import tempfile
import time

from runner import gvisor_lifecycle, nested_runtime, recovery
import runtime_identity


RUN_ID = "a" * 32
CGROUPS = Path("/sys/fs/cgroup")
LIMITS = {"memory.max": "167772160", "memory.swap.max": "0", "pids.max": "56", "cpu.max": "25000 100000"}
UNIT_LIMITS = {"memory.max": "402653184", "memory.swap.max": "0", "pids.max": "128", "cpu.max": "50000 100000"}
ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}


def nested(stage, group, outer_mount, supervisor_id):
    assert os.geteuid() == os.getegid() == 0
    assert Path("/proc/self/cgroup").read_text().strip() == f"0::/{group.relative_to(CGROUPS)}"
    uid, gid = supervisor_id
    name = pwd.getpwuid(uid).pw_name
    nested_runtime.verify_outer_map("uid", name, uid, {0})
    nested_runtime.verify_outer_map("gid", name, gid, {0})
    host_uid = int(Path("/proc/self/uid_map").read_text().splitlines()[1].split()[1])
    print(f"Mapped host UID {host_uid}", flush=True)
    nested_runtime.run(stage / "assets", group, RUN_ID, LIMITS, outer_mount,
                       (stage / "supervisor-only",), lambda: None)


def control(stage):
    cgroup = Path("/proc/self/cgroup").read_text().strip()
    assert cgroup.startswith("0::/") and cgroup.endswith("/omnichat-subuid-runtime-check.service/launcher")
    relative = cgroup[4:].removesuffix("/launcher")
    unit = CGROUPS / relative
    gvisor_lifecycle._check_limits(unit, UNIT_LIMITS)
    assert (unit / "launcher" / "cgroup.procs").read_text().split() == [str(os.getpid())]
    (unit / "cgroup.subtree_control").write_text("+cpu +memory +pids\n")
    group = unit / f"run-{RUN_ID}"
    group.mkdir(mode=0o700)
    try:
        for name, value in LIMITS.items():
            (group / name).write_text(value + "\n")
        gvisor_lifecycle._check_limits(group, LIMITS)
        canary = stage / "supervisor-only"
        canary.write_text("disposable test data\n")
        canary.chmod(0o600)

        def attach():
            (group / "cgroup.procs").write_text("0\n")

        argv = ["/usr/bin/rootlesskit", f"--state-dir={stage / 'rootless'}", "--", "/usr/bin/python3", "-I", "-B",
                sys.argv[0], "nested", str(group), os.readlink("/proc/self/ns/mnt"), str(os.geteuid()), str(os.getegid())]
        with tempfile.TemporaryFile(dir=stage) as stderr:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr,
                                       preexec_fn=attach, env=ENV)
            try:
                observed = None
                mapped = None
                value = None
                deadline = time.monotonic() + 14
                while time.monotonic() < deadline:
                    if not select.select([process.stdout], [], [], 0.1)[0]:
                        if process.poll() is not None:
                            break
                        continue
                    line = process.stdout.readline(1024).decode().strip()
                    if not line:
                        break
                    print(line, flush=True)
                    if line.startswith("Mapped host UID "):
                        mapped = int(line.rsplit(" ", 1)[1])
                        assert mapped not in {0, os.geteuid()}
                    elif line == "ready":
                        runtime_identity.UNIT_PATH = "/" + relative
                        observed = runtime_identity.inspect_runtime_identity(RUN_ID)
                        assert mapped is not None and observed == {"sentry": {mapped}, "gofer": {mapped}}, observed
                        gvisor_lifecycle._check_limits(group, LIMITS)
                    elif line == "385":
                        value = line
                assert process.wait(timeout=2) == 0 and observed and value == "385"
                print("PASS fixed guest used subordinate Sentry and gofer UIDs and returned 385", flush=True)
            except BaseException:
                stderr.seek(0)
                print(stderr.read(20000).decode(errors="replace"), file=sys.stderr, flush=True)
                raise
            finally:
                process.stdout.close()
    finally:
        recovery.stop_group(group, time.monotonic() + 5)
    print("PASS the delegated job cgroup is gone", flush=True)


def main():
    stage = Path(sys.argv[0]).parent
    if sys.argv[1:] == ["control"]:
        control(stage)
    else:
        _, mode, group, outer_mount, uid, gid = sys.argv
        assert mode == "nested"
        nested(stage, Path(group), outer_mount, (int(uid), int(gid)))
