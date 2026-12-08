"""Read host credentials from one live fixed job as its non-root owner."""

import os
from pathlib import Path
import pwd
import sys

from runner.fixed_profile import trusted_file
from runner.fixture_ipc import valid_run_id
from runner.launcher import UNIT_PATH


def inspect_runtime_identity(run_id: str, *, proc: Path = Path("/proc"),
                             cgroups: Path = Path("/sys/fs/cgroup")) -> dict[str, set[int]]:
    if not valid_run_id(run_id):
        raise ValueError("Invalid fixture run ID")
    group = f"{UNIT_PATH}/run-{run_id}"
    expected = f"0::{group}"
    identities: dict[str, set[int]] = {"sentry": set(), "gofer": set()}
    for pid in (cgroups / group.lstrip("/") / "cgroup.procs").read_text().split():
        if not pid.isascii() or not pid.isdecimal() or int(pid) <= 1:
            raise ValueError("Invalid PID in fixture cgroup")
        process = proc / pid
        try:
            if (process / "cgroup").read_text().strip() != expected:
                continue
            fields = dict(line.split(":", 1) for line in (process / "status").read_text().splitlines() if ":" in line)
            name = fields["Name"].strip()
            arguments = (process / "cmdline").read_bytes().split(b"\0")
            if name == "gvisor_sentry":
                role = "sentry"
            elif name in {"gvisor_gofer", "runsc-gofer"} or b"gofer" in arguments[1:]:
                role = "gofer"
            else:
                continue
            uids = tuple(map(int, fields["Uid"].split()))
            gids = tuple(map(int, fields["Gid"].split()))
            if len(uids) != 4 or len(gids) != 4:
                raise ValueError("Invalid host credentials in process status")
            caps = int(fields["CapEff"], 16)
            seccomp, nnp = int(fields["Seccomp"]), int(fields["NoNewPrivs"])
            if (process / "cgroup").read_text().strip() != expected:
                continue
        except FileNotFoundError:
            continue
        identities[role].update(uids)
        print(f"Runtime identity {role} pid={pid} uid={uids} gid={gids} "
              f"cap_eff={caps:x} seccomp={seccomp} no_new_privs={nnp}", flush=True)
    return identities


def report_runtime_identity(run_id: str, restricted_uids: set[int]) -> bool:
    try:
        identities = inspect_runtime_identity(run_id)
    except (OSError, KeyError, ValueError) as error:
        resource = f" ({Path(error.filename).name})" if isinstance(error, OSError) and error.filename else ""
        print(f"UNVERIFIED runtime identities: {type(error).__name__}{resource}", flush=True)
        return False
    shared = any(uids & restricted_uids for uids in identities.values())
    if shared:
        print("OBSERVED a runtime process shares a supervisor UID", flush=True)
    if not all(identities.values()):
        print("UNVERIFIED runtime identities: missing Sentry or gofer", flush=True)
        return False
    if not shared:
        print("OBSERVED separate runtime UIDs; write access still needs verification", flush=True)
    print("PASS recorded Sentry and gofer host identities", flush=True)
    return True


def main() -> None:
    if not sys.flags.isolated or len(sys.argv) != 3:
        raise SystemExit("Start the identity probe with python3 -I, a run ID and app UID")
    runner = pwd.getpwnam("omnichat-runner")
    app_uid = int(sys.argv[2])
    status_uid = pwd.getpwnam("omnichat-status").pw_uid
    restricted = {0, runner.pw_uid, status_uid, app_uid}
    if (len(restricted) != 4 or app_uid < 0 or os.geteuid() != runner.pw_uid
            or os.getegid() != runner.pw_gid or not set(os.getgroups()) <= {runner.pw_gid}):
        raise SystemExit("Start the read-only identity probe as the separate non-root runner account")
    trusted_file(Path(sys.argv[0]))
    if not report_runtime_identity(sys.argv[1], restricted):
        raise SystemExit(1)
