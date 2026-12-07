"""Reconcile the runner's private staging and delegated cgroups at startup."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import stat
import time

from .fixture_ipc import valid_run_id


_RUN_PREFIX = "run-"
_RECOVERY_SECONDS = 10


def require_private_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError(f"Runner directory is not private: {path.name}")


def _require_marker(info: os.stat_result) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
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


def _record_settled(directory: Path, run_id: str) -> None:
    name = directory / run_id
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        _require_marker(os.fstat(fd))
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_directory(directory)


def is_settled(directory: Path, run_id: str) -> bool:
    if not valid_run_id(run_id):
        raise ValueError("invalid run ID")
    try:
        info = (directory / run_id).lstat()
    except FileNotFoundError:
        return False
    _require_marker(info)
    return True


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


def recover(state: Path, unit: Path) -> Path:
    """Return the status directory only after all known runs have stopped.

    The caller holds the state lock and has verified its delegated unit.
    No process may launch a job until this returns.
    """
    deadline = time.monotonic() + _RECOVERY_SECONDS
    runs_dir, settled_dir = state / "runs", state / "settled"
    for directory in (runs_dir, settled_dir):
        directory.mkdir(mode=0o700, exist_ok=True)
        require_private_directory(directory)
    _sync_directory(state)

    groups, runs = _run_groups(unit), _staged_runs(runs_dir)
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError("Runner requires symlink-safe staging removal")
    # Keep one durable record through a crash between removal of the group
    # and removal of staging. The socket remains closed during reconciliation.
    for run_id in sorted(groups.keys() | runs.keys()):
        if time.monotonic() >= deadline:
            raise RuntimeError("Runner recovery deadline expired")
        if run_id in groups:
            if run_id not in runs:
                work = runs_dir / run_id
                work.mkdir(mode=0o700)
                _sync_directory(runs_dir)
                runs[run_id] = work
            stop_group(groups[run_id], deadline)
        _record_settled(settled_dir, run_id)
        shutil.rmtree(runs[run_id])
        _sync_directory(runs_dir)
    return settled_dir
