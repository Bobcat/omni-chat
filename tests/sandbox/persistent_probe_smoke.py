"""Exercise the fixed runner and coordinate one real crash."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys

from app.upstreams.runner.client import RunnerError
from tests.sandbox.python_fixture_client import PythonFixtureClient


def journal_count(message: str) -> int:
    journal = subprocess.check_output(
        ["/usr/bin/journalctl", "-u", "omnichat-launcher.service", "-n", "200", "--no-pager", "-o", "cat"],
        text=True, timeout=2,
    )
    return journal.splitlines().count(message)


async def wait_for(check, seconds: float, message: str) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not check():
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError(message)
        await asyncio.sleep(.1)


async def main(signal_dir: Path, identity_helper: Path, identity_only: bool) -> None:
    runner = PythonFixtureClient.for_smoke_test()
    assert runner is not None
    loop = asyncio.get_running_loop()
    await wait_for(lambda: runner.available, 8, "Launcher socket did not open")

    async def normal():
        assert await runner.run_fixture(loop.time() + 14) == "385"

    async def live_task():
        count = journal_count("Fixed guest ready")
        task = asyncio.create_task(runner.run_fixture(loop.time() + 14))
        try:
            await wait_for(lambda: task.done() or journal_count("Fixed guest ready") > count, 8,
                           "Guest did not reach readiness")
            if task.done():
                await task
                raise RuntimeError("Guest exited before the stop or crash check")
            return task
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    if not identity_only:
        await normal()
        await normal()
        print("PASS launcher returned 385 on two successive calls", flush=True)
    task = await live_task()
    try:
        assert runner.active_run_id is not None
        await asyncio.to_thread(
            subprocess.run,
            ["/usr/bin/sudo", "-n", "-u", "omnichat-runner", "--", "/usr/bin/python3", "-I", "-B",
             identity_helper, runner.active_run_id, str(os.geteuid())],
            stdin=subprocess.DEVNULL, check=True, timeout=3,
        )
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise RuntimeError("Fixed guest completed before the cancellation check")
    await normal()
    print("PASS launcher ran a new job after cancelled job cleanup", flush=True)
    if identity_only:
        return

    task = await live_task()
    starts = journal_count("Fixed launcher ready")
    (signal_dir / "crash-ready").touch(exist_ok=False)
    try:
        await task
    except RunnerError:
        pass
    else:
        raise RuntimeError("The controlled crash did not interrupt the guest")
    await wait_for(lambda: runner.available and journal_count("Fixed launcher ready") > starts, 15,
                   "Launcher did not reopen its socket after recovery")
    await normal()
    print("PASS live job recovered after launcher crash, then a new job returned 385", flush=True)


if __name__ == "__main__":
    _, stage, helper, mode = sys.argv
    asyncio.run(main(Path(stage), Path(helper), mode == "--identity-only"))
