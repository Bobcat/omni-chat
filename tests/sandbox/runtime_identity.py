"""Read host credentials from one live fixed job as its non-root owner."""

import os
from pathlib import Path
import pwd
import sys

from runner.sandbox.bundle import trusted_file
from runner.ipc import valid_run_id
from runner.sandbox.gvisor_lifecycle import runtime_members
from runner.launcher import UNIT_PATH


def inspect_runtime_identity(run_id: str, *, proc: Path = Path("/proc"),
                             cgroups: Path = Path("/sys/fs/cgroup"),
                             require_started: bool = False) -> dict[str, set[int]]:
    if not valid_run_id(run_id):
        raise ValueError("Invalid fixture run ID")
    group = cgroups / UNIT_PATH.lstrip("/") / f"run-{run_id}"
    identities: dict[str, set[int]] = {"sentry": set(), "gofer": set()}
    for member in runtime_members(group, proc=proc, cgroups=cgroups):
        identities[member.role].update(member.uids)
        print(f"Runtime identity {member.role} pid={member.pid} uid={member.uids} gid={member.gids} "
              f"cap_eff={member.capabilities:x} seccomp={member.seccomp} no_new_privs={member.no_new_privs}", flush=True)
        if require_started and member.role == "sentry" and (member.seccomp != 2 or member.no_new_privs != 1):
            raise ValueError("Sentry has not installed its filter")
    return identities


def report_runtime_identity(run_id: str, restricted_uids: set[int], *, require_started: bool = False) -> bool:
    try:
        identities = inspect_runtime_identity(run_id, require_started=require_started)
    except (OSError, KeyError, ValueError) as error:
        resource = f" ({Path(error.filename).name})" if isinstance(error, OSError) and error.filename else ""
        print(f"UNVERIFIED runtime identities: {type(error).__name__}{resource}", flush=True)
        return False
    if any(uids & restricted_uids for uids in identities.values()):
        print("OBSERVED a runtime process shares a supervisor UID", flush=True)
        return False
    if not all(identities.values()):
        print("UNVERIFIED runtime identities: missing Sentry or gofer", flush=True)
        return False
    if require_started and identities["sentry"] & identities["gofer"]:
        print("OBSERVED Python Sentry and gofer share a host UID", flush=True)
        return False
    if require_started:
        print("PASS live Python Sentry has seccomp filtering and no_new_privs", flush=True)
    print("PASS recorded separate Sentry and gofer host identities", flush=True)
    return True


def main() -> None:
    if not sys.flags.isolated or (len(sys.argv) != 3 and sys.argv[3:] != ["--started"]):
        raise SystemExit("Start the identity probe with python3 -I, a run ID and app UID")
    runner = pwd.getpwnam("omnichat-runner")
    app_uid = int(sys.argv[2])
    status_uid = pwd.getpwnam("omnichat-status").pw_uid
    restricted = {0, runner.pw_uid, status_uid, app_uid}
    if (len(restricted) != 4 or app_uid < 0 or os.geteuid() != runner.pw_uid
            or os.getegid() != runner.pw_gid or not set(os.getgroups()) <= {runner.pw_gid}):
        raise SystemExit("Start the read-only identity probe as the separate non-root runner account")
    trusted_file(Path(sys.argv[0]))
    if not report_runtime_identity(sys.argv[1], restricted, require_started=len(sys.argv) == 4):
        raise SystemExit(1)
