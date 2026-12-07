"""Opt-in kernel check with disposable processes in a delegated user unit."""

import os
from pathlib import Path
import signal
import subprocess
import tempfile

from runner import recovery


def main():
    uid = os.geteuid()
    group_path = Path("/proc/self/cgroup").read_text().strip().removeprefix("0::")
    launcher = Path("/sys/fs/cgroup") / group_path.lstrip("/")
    if not uid or not group_path.startswith(f"/user.slice/user-{uid}.slice/user@{uid}.service/"):
        raise SystemExit("not in the expected user slice")
    unit = launcher.parent
    if launcher.name != "launcher" or unit.name != "omnichat-runner-recovery-check.service":
        raise SystemExit("not in the delegated recovery test unit")
    if unit.stat().st_uid != uid:
        raise SystemExit("test unit is not owned by the operator")

    run_id = "a" * 32
    with tempfile.TemporaryDirectory(prefix="omnichat-kernel-recovery-") as directory:
        state = Path(directory)
        runs = state / "runs"
        runs.mkdir(mode=0o700)
        staged = runs / run_id
        staged.mkdir(mode=0o700)
        (staged / "runtime-state").write_bytes(b"synthetic stale state")
        job = unit / f"run-{run_id}"
        job.mkdir()
        children = []
        try:
            for _ in range(2):
                children.append(subprocess.Popen(
                    ["/usr/bin/sleep", "12"], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ))
            worker, sibling = children
            (job / "cgroup.procs").write_text(f"{worker.pid}\n")
            assert "populated 1" in (job / "cgroup.events").read_text().splitlines()
            with recovery.locked_state(state):
                settled = recovery.recover(state, unit)
            assert worker.wait(timeout=2) == -signal.SIGKILL
            assert sibling.poll() is None
            assert not job.exists() and not staged.exists()
            assert recovery.is_settled(settled, run_id)
            with recovery.locked_state(state):
                assert recovery.is_settled(recovery.recover(state, unit), run_id)
            print("PASS real job cgroup stopped; unrelated launcher child still running; staging removed")
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=2)
