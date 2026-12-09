"""Reconcile the runner's private staging and delegated cgroups at startup."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import stat
import struct
import time
import uuid

from .fixture_ipc import valid_run_id


_RUN_PREFIX = "run-"
_RECOVERY_SECONDS = 10
_RECEIPT_AGE_NS = 24 * 60 * 60 * 1_000_000_000
_RECEIPT = struct.Struct("!16sQ")


def require_private_directory(path: Path, *, mode: int = 0o700) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode:
        raise RuntimeError(f"Runner directory is not private: {path.name}")


def _require_marker(info: os.stat_result, owner_uid: int | None = None) -> None:
    owner_uid = os.geteuid() if owner_uid is None else owner_uid
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise RuntimeError("Invalid runner state marker")


@contextmanager
def locked_state(state: Path):
    """Prevent two runner processes from reconciling the same state."""
    require_private_directory(state)
    fd = os.open(state / "runner.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        _require_marker(os.fstat(fd))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Runner state is already locked") from None
        yield
    finally:
        os.close(fd)


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _reserve(directory: Path, run_id: str) -> None:
    fd = os.open(directory / run_id, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        _require_marker(os.fstat(fd))
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_directory(directory)


def _boot_id() -> bytes:
    return uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()).bytes


def _stamp_settled(pending: Path) -> None:
    # Do this after cleanup, but before the atomic publish. A crash here
    # still leaves a pending marker and startup can repeat settlement.
    stamp = _RECEIPT.pack(_boot_id(), time.monotonic_ns())
    fd = os.open(pending, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        _require_marker(os.fstat(fd))
        if os.write(fd, stamp) != len(stamp):
            raise RuntimeError("Incomplete runner receipt")
        os.ftruncate(fd, len(stamp))
        os.fsync(fd)
    finally:
        os.close(fd)


def prune_settled(directory: Path) -> int:
    """Return the retained count. The caller holds the admission lock."""
    boot, now = _boot_id(), time.monotonic_ns()
    expired, retained = [], 0
    for path in directory.iterdir():
        if not valid_run_id(path.name):
            raise RuntimeError("Unexpected settled receipt")
        _require_marker(path.lstat())
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            _require_marker(os.fstat(fd))
            receipt = os.read(fd, _RECEIPT.size + 1)
        finally:
            os.close(fd)
        if len(receipt) != _RECEIPT.size:
            raise RuntimeError("Invalid settled receipt")
        receipt_boot, settled_at = _RECEIPT.unpack(receipt)
        if not settled_at or (receipt_boot == boot and settled_at > now):
            raise RuntimeError("Invalid settled receipt timestamp")
        # A local app or request stream cannot survive a host reboot.
        if receipt_boot != boot or now - settled_at >= _RECEIPT_AGE_NS:
            expired.append(path)
        else:
            retained += 1
    for path in expired:
        path.unlink()
    if expired:
        _sync_directory(directory)
    return retained


def is_settled(directory: Path, run_id: str, *, owner_uid: int | None = None) -> bool:
    if not valid_run_id(run_id):
        raise ValueError("invalid run ID")
    try:
        info = (directory / run_id).lstat()
    except FileNotFoundError:
        return False
    _require_marker(info, owner_uid)
    return True


def reserve(state: Path, run_id: str, *, mp3: bool = False) -> None:
    """Record admission durably before creating any job processes or staging."""
    if is_settled(state / "settled", run_id):
        raise FileExistsError("Run ID has already settled")
    if is_settled(state / ("pending" if mp3 else "pending-mp3"), run_id):
        raise FileExistsError("Run ID already reserved by another profile")
    _reserve(state / ("pending-mp3" if mp3 else "pending"), run_id)


def _run_groups(unit: Path) -> dict[str, Path]:
    groups = {}
    for path in unit.iterdir():
        if path.is_symlink():
            raise RuntimeError("Unexpected link in the runner cgroup")
        if not path.is_dir() or path.name == "launcher":
            continue
        run_id = path.name.removeprefix(_RUN_PREFIX)
        if path.name == run_id or not valid_run_id(run_id):
            raise RuntimeError("Unexpected cgroup in the runner unit")
        if any(child.is_dir() or child.is_symlink() for child in path.iterdir()):
            raise RuntimeError("Unexpected child of a runner job cgroup")
        groups[run_id] = path
    return groups


def _staged_runs(directory: Path) -> dict[str, Path]:
    runs = {}
    for path in directory.iterdir():
        if not valid_run_id(path.name):
            raise RuntimeError("Unexpected entry in runner staging")
        require_private_directory(path)
        runs[path.name] = path
    return runs


def stop_group(group: Path, deadline: float) -> None:
    (group / "cgroup.kill").write_text("1\n")
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Runner cgroup did not empty before the recovery deadline")
        if "populated 0" in (group / "cgroup.events").read_text().splitlines():
            group.rmdir()
            return
        time.sleep(min(0.02, remaining))


def _settle(state: Path, run_id: str, group: Path | None, work: Path | None,
            deadline: float, *, mp3: bool = False) -> None:
    if time.monotonic() >= deadline:
        raise RuntimeError("Runner recovery deadline expired")
    pending = state / ("pending-mp3" if mp3 else "pending") / run_id
    settled = state / "settled"
    _require_marker(pending.lstat())
    if is_settled(settled, run_id):
        raise RuntimeError("A settled run still has pending work")
    if group is not None:
        stop_group(group, deadline)
    if work is not None:
        require_private_directory(work)
        if not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError("Runner requires symlink-safe staging removal")
        shutil.rmtree(work)
        _sync_directory(work.parent)
    # MP3 replies on the request socket and does not use a status receipt.
    # Publish or forget admission only after both the cgroup and staging are gone.
    if mp3:
        pending.unlink()
    else:
        _stamp_settled(pending)
        pending.rename(settled / run_id)
        _sync_directory(settled)
    _sync_directory(pending.parent)


def settle_run(state: Path, unit: Path, run_id: str, *, mp3: bool = False) -> None:
    """Settle one admitted run without disturbing another profile's job."""
    if not valid_run_id(run_id):
        raise ValueError("invalid run ID")
    group = unit / f"{_RUN_PREFIX}{run_id}"
    work = state / "runs" / run_id
    _settle(state, run_id, group if group.exists() else None, work if work.exists() else None,
            time.monotonic() + _RECOVERY_SECONDS, mp3=mp3)


def recover(state: Path, unit: Path, *, receipt_mode: int = 0o700) -> Path:
    """Return the status directory only after all known runs have stopped.

    The caller holds the state lock and has verified its delegated unit.
    No process may launch a job until this returns.
    """
    deadline = time.monotonic() + _RECOVERY_SECONDS
    runs_dir, pending_dir, settled_dir = state / "runs", state / "pending", state / "settled"
    mp3_dir = state / "pending-mp3"
    for directory in (runs_dir, pending_dir, mp3_dir):
        directory.mkdir(mode=0o700, exist_ok=True)
        require_private_directory(directory)
    settled_dir.mkdir(mode=receipt_mode, exist_ok=True)
    require_private_directory(settled_dir, mode=receipt_mode)
    _sync_directory(state)

    groups, runs = _run_groups(unit), _staged_runs(runs_dir)
    pending = set()
    mp3_pending = set()
    for directory, markers in ((pending_dir, pending), (mp3_dir, mp3_pending)):
        for receipt in directory.iterdir():
            if not valid_run_id(receipt.name):
                raise RuntimeError("Unexpected pending receipt")
            _require_marker(receipt.lstat())
            markers.add(receipt.name)
    if pending & mp3_pending:
        raise RuntimeError("Run ID reserved by both profiles")
    pending |= mp3_pending
    for run_id in sorted(groups.keys() | runs.keys() | pending):
        if is_settled(settled_dir, run_id):
            raise RuntimeError("A settled run still has pending work")
        if run_id not in pending:
            _reserve(pending_dir, run_id)
        _settle(state, run_id, groups.get(run_id), runs.get(run_id), deadline, mp3=run_id in mp3_pending)
    return settled_dir
