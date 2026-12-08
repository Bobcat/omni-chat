"""Verify recovery of a disposable gVisor job after the lab unit restarts."""

import os
from pathlib import Path
import pwd
import re
import sys

from runner import fixture_ipc, recovery


UNIT_GROUP = "/system.slice/omnichat-gvisor-probe.service"


def sentry_disappeared(pid: str, started: str) -> bool:
    try:
        value = (Path("/proc") / pid / "stat").read_text()
    except FileNotFoundError:
        return True
    return value.rsplit(")", 1)[1].split()[19] != started


def main():
    state = Path(os.environ.get("STATE_DIRECTORY", ""))
    if (not sys.flags.isolated or len(sys.argv) != 2 or not fixture_ipc.valid_run_id(sys.argv[1])
            or state.parent != Path("/var/lib")
            or not re.fullmatch(r"omnichat-gvisor-restart-[A-Za-z0-9]{6}", state.name)
            or os.geteuid() != pwd.getpwnam("omnichat-runner").pw_uid or os.geteuid() == 0
            or Path("/proc/self/cgroup").read_text().strip() != f"0::{UNIT_GROUP}/launcher"
            or "NoNewPrivs:\t1" not in Path("/proc/self/status").read_text().splitlines()):
        raise SystemExit("Start recovery only in the disposable gVisor unit with no new privileges")
    unit = Path(f"/sys/fs/cgroup{UNIT_GROUP}")
    run_id = sys.argv[1]
    workdir = state / "runs" / run_id
    group = unit / f"run-{run_id}"
    with recovery.locked_state(state):
        marker = (state / "crashed").read_text()
        if not re.fullmatch(r"[1-9][0-9]+ [0-9]+\n", marker):
            raise SystemExit("The previous launcher did not record a live Sentry")
        pid, started = marker.split()
        recovery.require_private_directory(workdir)
        if not (workdir / "concurrent" / group.name / "config.json").is_file():
            raise SystemExit("Expected the actual gVisor bundle before recovery")
        settled = recovery.recover(state, unit)
        if (group.exists() or workdir.exists() or not recovery.is_settled(settled, run_id)
                or not sentry_disappeared(pid, started)):
            raise SystemExit("Restart recovery did not settle the old gVisor run")
        print("PASS restart removed the old gVisor cgroup and bundle, and recorded the run settled", flush=True)
