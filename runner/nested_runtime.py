"""Run each profile under subordinate IDs outside the supervisor and other profile."""

import ctypes
import os
from pathlib import Path
import select
import signal
import socket
import shutil
import stat
import struct
import time
import traceback
from collections.abc import Callable

from . import fixed_profile, gvisor_lifecycle, mp3_profile


_SUBORDINATE_COUNT = 65536
_PROFILE_ID_COUNT = _SUBORDINATE_COUNT // 2
_PHASE_SECONDS = 5
_SCRATCH = Path("/tmp")
_MS_RDONLY, _MS_NOSUID, _MS_NODEV, _MS_NOEXEC, _MS_REMOUNT = 1, 2, 4, 8, 32
_MS_REC, _MS_PRIVATE = 1 << 14, 1 << 18
_MS_BIND = 1 << 12
_CLONE_NEWIPC, _CLONE_NEWUSER, _CLONE_NEWNET = 0x08000000, 0x10000000, 0x40000000
_HOST_MASK_DIRS = (Path("/dev/shm"), Path("/dev/mqueue"), Path("/run"))
_HOST_MASK_FLAGS = _MS_RDONLY | _MS_NOSUID | _MS_NODEV | _MS_NOEXEC
_HOST_MASK_STAT_FLAGS = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
_PID = struct.Struct("!I")


def _profile_start(mp3: Path | None) -> int:
    # RootlessKit's outer IDs 1 through 65536 are the verified subordinate range.
    return 1 if mp3 is None else 1 + _PROFILE_ID_COUNT


def verify_outer_map(kind: str, account_name: str, account_id: int, protected_ids: set[int]) -> None:
    rows = [tuple(map(int, row.split())) for row in Path(f"/proc/self/{kind}_map").read_text().splitlines()]
    own, others = [], []
    for line in Path(f"/etc/sub{kind}").read_text().splitlines():
        owner, start, count = line.split(":")
        ranges = own if owner in {account_name, str(account_id)} else others
        ranges.append((int(start), int(start) + int(count)))
    if account_id > 0 and len(rows) == 2 and rows[0] == (0, account_id, 1) and len(rows[1]) == 3:
        inner, host, count = rows[1]
        if (inner == 1 and count == _SUBORDINATE_COUNT and host > 0
                and any(start <= host and host + count <= end for start, end in own)
                and not any(start < host + count and host < end for start, end in others)
                and not any(host <= value < host + count for value in protected_ids | {account_id})):
            database = "/etc/passwd" if kind == "uid" else "/etc/group"
            local_ids = (int(line.split(":")[2]) for line in Path(database).read_text().splitlines() if line)
            if not any(host <= value < host + count for value in local_ids):
                return
    raise RuntimeError("Unexpected rootless UID or GID mapping")


def _checked(result: int, operation: str) -> None:
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, f"{operation}: {os.strerror(error)}")


def _mount_input(libc, source: Path, destination: Path) -> None:
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o444):
        raise RuntimeError("Invalid MP3 input staging")
    destination.touch()
    _checked(libc.mount(os.fsencode(source), os.fsencode(destination), None, ctypes.c_ulong(_MS_BIND), None),
             "bind one inspection input")
    flags = _MS_BIND | _MS_REMOUNT | _MS_RDONLY | _MS_NOSUID | _MS_NODEV | _MS_NOEXEC
    _checked(libc.mount(None, os.fsencode(destination), None, ctypes.c_ulong(flags), None), "seal inspection input")
    required = os.ST_RDONLY | os.ST_NOEXEC | os.ST_NODEV | os.ST_NOSUID
    if os.statvfs(destination).f_flag & required != required:
        raise RuntimeError("Inspection input is not read-only and noexec")


def _stage(assets: Path, scratch: Path, launcher_mount: str, mp3: Path | None = None, *,
           launcher_pid_ns: str) -> None:
    if not launcher_mount or os.readlink("/proc/self/ns/mnt") == launcher_mount or os.geteuid() != 0:
        raise RuntimeError("Staging requires the separate RootlessKit mount namespace")
    if not launcher_pid_ns or os.readlink("/proc/self/ns/pid") == launcher_pid_ns:
        raise RuntimeError("Staging requires the separate RootlessKit PID namespace")
    libc = ctypes.CDLL(None, use_errno=True)
    _checked(libc.mount(None, b"/", None, ctypes.c_ulong(_MS_REC | _MS_PRIVATE), None), "make mounts private")
    # A new PID namespace alone still sees ancestor processes through inherited procfs.
    flags = _MS_NOSUID | _MS_NODEV | _MS_NOEXEC
    _checked(libc.mount(b"proc", b"/proc", b"proc", ctypes.c_ulong(flags), None), "mount private procfs")
    if os.readlink("/proc/self") != str(os.getpid()):
        raise RuntimeError("procfs does not show job-local PIDs")
    for path in _HOST_MASK_DIRS:
        _checked(libc.mount(b"tmpfs", os.fsencode(path), b"tmpfs", ctypes.c_ulong(_HOST_MASK_FLAGS),
                            b"size=64k,mode=0555"), f"mask host directory {path}")
    owner = _profile_start(mp3)
    _checked(libc.mount(b"tmpfs", os.fsencode(scratch), b"tmpfs", ctypes.c_ulong(_MS_NOSUID | _MS_NODEV | _MS_NOEXEC),
                        f"size=48m,mode=0700,uid={owner},gid={owner}".encode()), "mount private job scratch")
    image = scratch / "rootfs"
    image.mkdir(mode=0o755)
    _checked(libc.mount(b"tmpfs", os.fsencode(image), b"tmpfs", ctypes.c_ulong(_MS_NOSUID | _MS_NODEV),
                        b"size=32m,mode=0755"), "mount fixed image")
    if mp3 is None:
        fixed_profile.stage_bundle(assets, scratch)
    else:
        fixed_profile.stage_bundle(assets, scratch, guest=mp3_profile.GUEST)
        executable = image / "usr/bin/ffprobe"
        shutil.copyfile(assets / "ffprobe", executable)
        executable.chmod(0o555)
        _mount_input(libc, mp3, image / "input.mp3")
    (scratch / "config.json").chmod(0o444)
    _checked(libc.mount(None, os.fsencode(image), None, ctypes.c_ulong(_MS_REMOUNT | _MS_RDONLY | _MS_NOSUID | _MS_NODEV),
                        None), "seal fixed image read-only")


def _receive(channel: socket.socket, size: int, check_cancelled: Callable[[], None]) -> bytes:
    deadline = time.monotonic() + _PHASE_SECONDS
    result = bytearray()
    while time.monotonic() < deadline:
        check_cancelled()
        if select.select([channel], [], [], 0.05)[0]:
            part = channel.recv(size - len(result))
            if not part:
                raise RuntimeError("Nested runtime closed before its next verified phase")
            result.extend(part)
            if len(result) == size:
                return bytes(result)
    raise RuntimeError("Nested runtime setup timed out")


def _expect(channel: socket.socket, token: bytes, check_cancelled: Callable[[], None]) -> None:
    if _receive(channel, 1, check_cancelled) != token:
        raise RuntimeError("Unexpected message from the nested runtime")


def verify_runtime_members(group: Path, sentry_pid: int, owner: int) -> None:
    members = gvisor_lifecycle.runtime_members(group, job_pid_namespace=True)
    expected = (owner,) * 4
    if not (any(entry.role == "sentry" and entry.pid == sentry_pid for entry in members)
            and any(entry.role == "gofer" for entry in members)
            and all(entry.uids == entry.gids == expected for entry in members)):
        raise RuntimeError("Sentry and gofer did not acquire the subordinate credentials")


def _worker(channel: socket.socket, assets: Path, scratch: Path, group: Path, run_id: str,
            protected: tuple[Path, ...]) -> None:
    outer_ipc = os.readlink("/proc/self/ns/ipc")
    libc = ctypes.CDLL(None, use_errno=True)
    _checked(libc.unshare(_CLONE_NEWUSER | _CLONE_NEWNET | _CLONE_NEWIPC),
             "create nested user, network and IPC namespaces")
    channel.sendall(b"N")
    _expect(channel, b"M", lambda: None)
    os.setgroups([])
    os.setresgid(0, 0, 0)
    os.setresuid(0, 0, 0)
    if (os.geteuid() != 0 or os.getegid() != 0 or os.getgroups()
            or {name for _, name in socket.if_nameindex()} != {"lo"}
            or not os.statvfs(scratch).f_flag & os.ST_NOEXEC
            or not os.statvfs(scratch / "rootfs").f_flag & os.ST_RDONLY
            or any(os.access(path, os.W_OK, effective_ids=True) for path in protected)):
        raise RuntimeError("Nested runtime is not isolated from supervisor files and cgroups")
    if os.readlink("/proc/self/ns/ipc") == outer_ipc:
        raise RuntimeError("Nested runtime does not have private IPC")
    if any(os.statvfs(path).f_flag & _HOST_MASK_STAT_FLAGS != _HOST_MASK_STAT_FLAGS
           or any(path.iterdir()) for path in _HOST_MASK_DIRS):
        raise RuntimeError("Nested runtime does not have sealed host directory masks")
    # A separate legacy runtime directory would leave another socket path open.
    try:
        legacy_is_masked = Path("/var/run").samefile("/run")
    except FileNotFoundError:
        pass  # The legacy pathname does not exist in this mount view.
    else:
        if not legacy_is_masked:
            raise RuntimeError("The legacy runtime directory is not covered by the /run mask")
    runtime = fixed_profile.runtime_command(assets, scratch)
    sentry = gvisor_lifecycle.create_checked(runtime, scratch, group, run_id, _PHASE_SECONDS)
    # The supervisor checks this PID in the actual job cgroup before starting.
    channel.sendall(_PID.pack(sentry))
    _expect(channel, b"S", lambda: None)
    channel.close()
    gvisor_lifecycle.start_checked(runtime, run_id, sentry, 8, lambda: None)


def run(assets: Path, group: Path, run_id: str, limits: dict[str, str], launcher_mount: str,
        protected: tuple[Path, ...], check_cancelled: Callable[[], None], *,
        launcher_pid_ns: str, mp3: Path | None = None) -> None:
    """The supervisor owns cgroup checks, admission, and final cleanup."""
    owner = _profile_start(mp3)
    _stage(assets, _SCRATCH, launcher_mount, mp3, launcher_pid_ns=launcher_pid_ns)
    check_cancelled()
    protected = (*protected, group / "cgroup.procs", group.parent / "launcher" / "cgroup.procs",
                 *(group / control for control in limits))
    supervisor, worker = socket.socketpair()
    with supervisor, worker:
        pid = os.fork()
        if pid == 0:
            supervisor.close()
            try:
                _worker(worker, assets, _SCRATCH, group, run_id, protected)
            except BaseException:
                traceback.print_exc()
                os._exit(1)
            os._exit(0)
        worker.close()
        reaped = False
        try:
            _expect(supervisor, b"N", check_cancelled)
            child = Path("/proc") / str(pid)
            for kind in ("uid", "gid"):
                (child / f"{kind}_map").write_text(f"0 {owner} {_PROFILE_ID_COUNT}\n")
            supervisor.sendall(b"M")
            sentry_pid, = _PID.unpack(_receive(supervisor, _PID.size, check_cancelled))
            verify_runtime_members(group, sentry_pid, owner)
            gvisor_lifecycle._check_limits(group, limits)
            check_cancelled()
            supervisor.sendall(b"S")
            _, status = os.waitpid(pid, 0)
            reaped = True
            if os.waitstatus_to_exitcode(status) != 0:
                raise RuntimeError("Nested runtime did not complete successfully")
        finally:
            if not reaped:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.waitpid(pid, 0)
