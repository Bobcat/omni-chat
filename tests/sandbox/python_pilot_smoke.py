"""Use fixed test programs to exercise the separate-account Python pilot."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys

from app.tools.contract import ToolError
from app.upstreams.python_probe import PythonProbeRunner
from tests.sandbox.persistent_probe_smoke import wait_for


_CALCULATION = "import math\nassert math.isqrt(81) == 9\nprint(sum(n*n for n in range(1, 1001)))"
_HOLD = "import time\ntime.sleep(60)"


async def main(identity: Path) -> None:
    runner = PythonProbeRunner.configured("1", pilot=True)
    assert runner is not None
    loop = asyncio.get_running_loop()
    await wait_for(lambda: runner.available, 8, "Python and status sockets did not open")

    async def normal():
        assert await runner.run(loop.time() + 14, code=_CALCULATION) == "333833500\n"

    async def settled():
        deadline = loop.time() + 12
        while not runner.available and loop.time() < deadline:
            await runner.refresh()
            await asyncio.sleep(.1)
        assert runner.available, "The status service did not confirm teardown"

    await normal()
    print("PASS text Python returned 333833500 through the launcher", flush=True)
    for code, error in (
        ("print('x' * 4097)", "exceeded its output limit"),
        ("import sys\nsys.stderr.write('x' * 4097)", "exceeded its output limit"),
        ("print(chr(27))", "returned invalid text"),
    ):
        try:
            await runner.run(loop.time() + 14, code=code)
        except ToolError as failure:
            assert error in str(failure) and runner.available
        else:
            raise RuntimeError("The launcher accepted unexpected output")
    print("PASS text Python refused excess stdout and stderr and non-text output", flush=True)

    task = asyncio.create_task(runner.run(loop.time() + 14, code=_HOLD))
    try:
        deadline = loop.time() + 5
        while loop.time() < deadline and not task.done():
            if runner.pending is not None:
                # Observe live processes with the existing read-only helper.
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["/usr/bin/sudo", "-n", "-u", "omnichat-runner", "--",
                     "/usr/bin/python3", "-I", "-B", identity, runner.pending, str(os.geteuid())],
                    capture_output=True, timeout=2,
                )
                if result.returncode == 0:
                    break
            await asyncio.sleep(.1)
        else:
            raise RuntimeError("Could not observe the isolated Python sandbox before cancelling")
        assert not runner.available
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise RuntimeError("Python already finished before cancellation")

    assert runner.pending is not None and not runner.available
    await settled()
    await normal()
    print("PASS stopping live text Python released its slot only after settlement", flush=True)

    started = loop.time()
    try:
        await runner.run(started + 14, code=_HOLD)
    except ToolError:
        assert loop.time() - started <= 15
    else:
        raise RuntimeError("A long Python script was not stopped")
    await settled()
    await normal()
    print("PASS text Python stops over its runtime budget and runs again after cleanup", flush=True)


if __name__ == "__main__":
    _, helper = sys.argv
    asyncio.run(main(Path(helper)))
