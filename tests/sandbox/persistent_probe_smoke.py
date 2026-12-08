"""Exercise the fixed runner through the app client and coordinate one real crash."""

import asyncio
import os
from pathlib import Path
import pwd
import subprocess
import sys

from app.tools.contract import ToolError
from app.upstreams.python_probe import PythonProbeRunner
from runner.fixture_ipc import valid_run_id
from runner.launcher import UNIT_PATH


def inspect_runtime_identity(run_id: str, *, proc: Path = Path("/proc"),
                             cgroups: Path = Path("/sys/fs/cgroup")) -> dict[str, set[int]]:
    """Record host credentials of the Sentry and gofer while the fixed guest holds."""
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
            elif name == "gvisor_gofer" or b"gofer" in arguments[1:]:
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


def report_runtime_identity(run_id: str) -> None:
    try:
        identities = inspect_runtime_identity(run_id)
    except (OSError, KeyError, ValueError) as error:
        print(f"UNVERIFIED runtime identities: {type(error).__name__}", flush=True)
        return
    restricted = {0, os.geteuid(), pwd.getpwnam("omnichat-runner").pw_uid, pwd.getpwnam("omnichat-status").pw_uid}
    if any(uids & restricted for uids in identities.values()):
        print("UNVERIFIED runtime separation: a runtime process shares a supervisor UID", flush=True)
    elif not all(identities.values()):
        print("UNVERIFIED runtime identities: missing Sentry or gofer", flush=True)
    else:
        print("OBSERVED separate runtime UIDs; write access still needs verification", flush=True)


def ready_count() -> int:
    journal = subprocess.check_output(
        ["/usr/bin/journalctl", "-u", "omnichat-launcher.service", "-n", "200", "--no-pager", "-o", "cat"],
        text=True, timeout=2,
    )
    return journal.splitlines().count("Fixed guest ready")


async def wait_for(check, seconds: float, message: str) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not check():
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError(message)
        await asyncio.sleep(.1)


async def main(signal_dir: Path) -> None:
    runner = PythonProbeRunner.configured("1")
    assert runner is not None
    loop = asyncio.get_running_loop()
    await wait_for(lambda: runner.available, 8, "Launcher and status sockets did not open")

    async def normal():
        assert await runner.run(loop.time() + 14) == "385"

    async def live_task():
        count = ready_count()
        task = asyncio.create_task(runner.run(loop.time() + 14))
        try:
            await wait_for(lambda: task.done() or ready_count() > count, 8, "Guest did not reach readiness")
            if task.done():
                await task
                raise RuntimeError("Guest exited before the stop or crash check")
            return task
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def settled():
        deadline = loop.time() + 12
        while not runner.available:
            if loop.time() >= deadline:
                raise RuntimeError("Did not confirm settlement after cleanup")
            await runner.refresh()
            await asyncio.sleep(.1)

    await normal()
    await normal()
    print("PASS launcher returned 385 on two successive calls", flush=True)
    task = await live_task()
    try:
        assert runner.pending is not None
        report_runtime_identity(runner.pending)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise RuntimeError("Fixed guest completed before the cancellation check")
    assert not runner.available and runner.pending is not None
    await settled()
    print("PASS cancelled job settled through the separate status service", flush=True)

    task = await live_task()
    (signal_dir / "crash-ready").touch(exist_ok=False)
    try:
        await task
    except ToolError:
        pass
    else:
        raise RuntimeError("The controlled crash did not interrupt the guest")
    assert runner.pending is not None and not runner.available
    await settled()
    await normal()
    print("PASS live job recovered after launcher crash, then a new job returned 385", flush=True)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
