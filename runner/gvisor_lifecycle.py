"""Start a staged OCI bundle only after verifying its Sentry."""

import ctypes
import os
from pathlib import Path
import subprocess
import time
from collections.abc import Callable


_PR_SET_CHILD_SUBREAPER = 36


def _adopt_detached_sentry() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    zero = ctypes.c_ulong(0)
    if libc.prctl(_PR_SET_CHILD_SUBREAPER, ctypes.c_ulong(1), zero, zero, zero) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def _sentry_pid(pidfile: Path, group: Path) -> int:
    try:
        contents = pidfile.read_text().strip()
    except FileNotFoundError:
        raise RuntimeError("No Sentry verified before start") from None
    if not contents.isdecimal() or int(contents) <= 1:
        raise RuntimeError("No Sentry verified before start")
    proc = (Path("/proc") / contents / "cgroup").read_text().strip()
    relative = group.relative_to("/sys/fs/cgroup")
    if proc != f"0::/{relative}":
        raise RuntimeError("Sentry is outside the job cgroup")
    return int(contents)


def _check_limits(group: Path, limits: dict[str, str]) -> None:
    for controller, expected in limits.items():
        if (group / controller).read_text().strip() != expected:
            raise RuntimeError(f"Sentry hard limit changed: {controller}")


def wait_for_sentry(pid: int, seconds: float, check_cancelled: Callable[[], None]) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        check_cancelled()
        finished_pid, status = os.waitpid(pid, os.WNOHANG)
        if finished_pid == pid:
            code = os.waitstatus_to_exitcode(status)
            if code != 0:
                raise RuntimeError(f"Sentry exited with status {code}")
            return
        time.sleep(0.02)
    raise RuntimeError("Sentry exit deadline expired")


def run_checked(runtime: list[str], bundle: Path, group: Path, name: str,
                limits: dict[str, str], seconds: float, check_cancelled: Callable[[], None]) -> None:
    """Run inside the caller's bounded job cgroup, using its pinned runtime.

    The caller owns staging, runtime verification, the outer deadline and
    final teardown. No paths or arguments here may come from an IPC request.
    """
    pidfile = bundle / "sentry.pid"
    check_cancelled()
    # A separate runsc wait can miss the status of a short-lived guest.
    # The pinned runtime's boot process exits with the workload.
    _adopt_detached_sentry()
    subprocess.run([*runtime, "create", "--bundle", str(bundle), "--pid-file", str(pidfile), name],
                   stdin=subprocess.DEVNULL, check=True, timeout=seconds)
    pid = _sentry_pid(pidfile, group)
    try:
        exited, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        raise RuntimeError("Launcher did not adopt the verified Sentry") from None
    if exited != 0:
        raise RuntimeError("Sentry exited before start")
    _check_limits(group, limits)
    check_cancelled()
    subprocess.run([*runtime, "start", name], stdin=subprocess.DEVNULL, check=True, timeout=seconds)
    wait_for_sentry(pid, seconds, check_cancelled)
