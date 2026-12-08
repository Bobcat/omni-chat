"""Exercise the fixed runner through the app client and coordinate one real crash."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys

from app.tools.contract import ToolError
from app.upstreams.python_probe import PythonProbeRunner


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


async def main(signal_dir: Path, identity_helper: Path | None = None) -> None:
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

    if identity_helper is None:
        await normal()
        await normal()
        print("PASS launcher returned 385 on two successive calls", flush=True)
    task = await live_task()
    try:
        if identity_helper is not None:
            assert runner.pending is not None
            await asyncio.to_thread(
                subprocess.run,
                ["/usr/bin/sudo", "-n", "-u", "omnichat-runner", "--", "/usr/bin/python3", "-I", "-B",
                 identity_helper, runner.pending, str(os.geteuid())],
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
    assert not runner.available and runner.pending is not None
    await settled()
    print("PASS cancelled job settled through the separate status service", flush=True)
    if identity_helper is not None:
        return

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
    asyncio.run(main(*(Path(argument) for argument in sys.argv[1:])))
