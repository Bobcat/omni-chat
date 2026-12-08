"""Disposable fixed gVisor job under a nested subordinate UID."""

import ctypes
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
import traceback

from runner import fixed_profile, gvisor_lifecycle, recovery
import runtime_identity


RUN_ID = "a" * 32
CGROUPS = Path("/sys/fs/cgroup")
LIMITS = {"memory.max": "167772160", "memory.swap.max": "0", "pids.max": "56", "cpu.max": "25000 100000"}
UNIT_LIMITS = {"memory.max": "402653184", "memory.swap.max": "0", "pids.max": "128", "cpu.max": "50000 100000"}
ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}


def checked_syscall(result, label):
    if result != 0:
        raise OSError(ctypes.get_errno(), label)


def absent_access(path):
    # Test the kernel's permission check without mutating either target.
    assert not os.access(path, os.W_OK, effective_ids=True), f"Unexpected write access: {path.name}"


def nested(stage, group, outer_mount, supervisor_id):
    assert os.geteuid() == os.getegid() == 0
    assert os.readlink("/proc/self/ns/mnt") != outer_mount
    uid, gid = supervisor_id
    for kind, account_id in (("uid", uid), ("gid", gid)):
        rows = [tuple(map(int, row.split())) for row in Path(f"/proc/self/{kind}_map").read_text().splitlines()]
        assert len(rows) == 2 and account_id > 0 and rows[0] == (0, account_id, 1)
        start, host_start, count = rows[1]
        assert start == 1 and count == 65536 and host_start > 0
        assert not host_start <= account_id < host_start + count
        if kind == "uid":
            mapped_uid = host_start
    assert Path("/proc/self/cgroup").read_text().strip() == f"0::/{group.relative_to(CGROUPS)}"
    work = stage / "job"
    libc = ctypes.CDLL(None, use_errno=True)
    checked_syscall(libc.mount(b"tmpfs", os.fsencode(work), b"tmpfs", ctypes.c_ulong(2 | 4 | 8),
                               b"size=48m,mode=0700,uid=1,gid=1"), "mount private job tmpfs")
    # Writable work stays noexec. The pinned interpreter image is a separate,
    # sealed read-only mount so gVisor can remount it without changing noexec.
    image = work / "rootfs"
    image.mkdir(mode=0o755)
    checked_syscall(libc.mount(b"tmpfs", os.fsencode(image), b"tmpfs", ctypes.c_ulong(2 | 4),
                               b"size=32m,mode=0755"), "mount temporary fixed image")
    assets = stage / "assets"
    fixed_profile.stage_bundle(assets, work)
    (work / "config.json").chmod(0o444)
    checked_syscall(libc.mount(None, os.fsencode(image), None, ctypes.c_ulong(32 | 1 | 2 | 4), None),
                    "seal temporary fixed image read-only")
    ready_r, ready_w = os.pipe()
    mapped_r, mapped_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(ready_r)
            os.close(mapped_w)
            checked_syscall(libc.unshare(0x10000000 | 0x40000000), "create nested user and network namespaces")
            os.write(ready_w, b"1")
            os.close(ready_w)
            assert os.read(mapped_r, 1) == b"1"
            os.close(mapped_r)
            os.setgroups([])
            os.setresgid(0, 0, 0)
            os.setresuid(0, 0, 0)
            assert {name for _, name in socket.if_nameindex()} == {"lo"}
            absent_access(stage / "supervisor-only")
            absent_access(group.parent / "launcher" / "cgroup.procs")
            assert os.statvfs(work).f_flag & os.ST_NOEXEC
            assert os.statvfs(image).f_flag & os.ST_RDONLY
            print("PASS nested credentials cannot write the supervisor canary or launcher cgroup", flush=True)
            print(f"Mapped host UID {mapped_uid}", flush=True)
            runtime = fixed_profile.runtime_command(assets, work) + ["--debug", f"--debug-log={work / 'debug.log'}"]
            gvisor_lifecycle._adopt_detached_sentry()
            pidfile = work / "sentry.pid"
            subprocess.run([*runtime, "create", "--bundle", str(work), "--pid-file", str(pidfile), RUN_ID],
                           stdin=subprocess.DEVNULL, check=True, timeout=5)
            sentry = gvisor_lifecycle._sentry_pid(pidfile, group)
            finished, status = os.waitpid(sentry, os.WNOHANG)
            if finished:
                print(f"Sentry exited before start with {os.waitstatus_to_exitcode(status)}", file=sys.stderr, flush=True)
                raise RuntimeError("Sentry exited before start")
            subprocess.run([*runtime, "start", RUN_ID], stdin=subprocess.DEVNULL, check=True, timeout=5)
            gvisor_lifecycle.wait_for_sentry(sentry, 8, lambda: None)
            os._exit(0)
        except BaseException:
            traceback.print_exc()
            debug = work / "debug.log"
            if debug.is_file():
                lines = [line for line in debug.read_text(errors="replace").splitlines()
                         if "FATAL" in line or "permission denied" in line or "operation not permitted" in line]
                print("\n".join(lines[-20:]), file=sys.stderr, flush=True)
            os._exit(1)

    os.close(ready_w)
    os.close(mapped_r)
    try:
        assert os.read(ready_r, 1) == b"1"
        process = Path("/proc") / str(pid)
        (process / "uid_map").write_text("0 1 65536\n")
        (process / "gid_map").write_text("0 1 65536\n")
        os.write(mapped_w, b"1")
    finally:
        os.close(ready_r)
        os.close(mapped_w)
        _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0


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
