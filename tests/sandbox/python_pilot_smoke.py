"""Use fixed test programs to exercise the separate-account Python pilot."""

import asyncio
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys

from app.upstreams.runner.client import MAX_STDOUT_BYTES, PythonPreview, PythonRunnerClient, RunnerError
from runner.ipc import MAX_PYTHON_STDOUT_BYTES
from tests.sandbox.persistent_probe_smoke import wait_for


_CALCULATION = "import math\nassert math.isqrt(81) == 9\nprint(sum(n*n for n in range(1, 1001)))"
_HOLD = "import time\ntime.sleep(60)"
_CSV = b"team,score\nA,4\nB,8\nA,5\n"
_DATA_ANALYSIS = """\
import csv
import os
import numpy as np
import pandas as pd

with open('/input.csv', encoding='utf-8', newline='') as source:
    rows = list(csv.reader(source))
frame = pd.read_csv('/input.csv')
assert frame.shape == (len(rows) - 1, len(rows[0]))
assert np.array_equal(frame.groupby('team')['score'].sum().to_numpy(), [9, 8])
assert os.statvfs('/').f_flag & os.ST_RDONLY
assert os.statvfs('/input.csv').f_flag & os.ST_RDONLY
print(*frame.shape)
"""


async def check_libraries(runner: PythonRunnerClient) -> None:
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await runner.run(started + 14, code=_DATA_ANALYSIS, csv_input=(BytesIO(_CSV), len(_CSV)))
    assert result == "3 2\n", result
    print(f"PASS pandas, NumPy and csv analysed a read-only CSV in {loop.time() - started:.2f}s", flush=True)


async def check_output_limits(runner: PythonRunnerClient) -> None:
    loop = asyncio.get_running_loop()
    for size, stopped in ((MAX_STDOUT_BYTES + 1, False), (MAX_PYTHON_STDOUT_BYTES + 1, True)):
        result = await runner.run(loop.time() + 14, code=f"print('preview')\nprint('x' * {size})")
        assert result == PythonPreview("preview\n", stopped), result
    print("PASS 16 KiB preview and 64 KiB stop returned distinct tool results", flush=True)


async def main(identity: Path) -> None:
    runner = PythonRunnerClient.configured("1")
    assert runner is not None
    loop = asyncio.get_running_loop()
    await wait_for(lambda: runner.available, 8, "Python socket did not open")

    async def normal():
        assert await runner.run(loop.time() + 14, code=_CALCULATION) == "333833500\n"

    await normal()
    print("PASS text Python returned 333833500 through the launcher", flush=True)
    await check_libraries(runner)
    await check_output_limits(runner)
    for code, error, diagnostic in (
        ("import sys\nsys.stderr.write('x' * 4097)", "Python exceeded its output limit.", None),
        ("print(chr(27))", "Python returned invalid text.", None),
        ("row = {}\nrow['bedrag']", "Python did not complete successfully.", "KeyError on line 2: 'bedrag'"),
    ):
        try:
            await runner.run(loop.time() + 14, code=code)
        except RunnerError as failure:
            assert str(failure) == error and runner.available, str(failure)
            assert failure.diagnostic == diagnostic, failure.diagnostic
        else:
            raise RuntimeError("The launcher accepted unexpected output")
    print("PASS text Python refused invalid output and distinguished a script error", flush=True)

    task = asyncio.create_task(runner.run(loop.time() + 14, code=_HOLD))
    try:
        deadline = loop.time() + 5
        while loop.time() < deadline and not task.done():
            if runner.active_run_id is not None:
                # Observe live processes with the existing read-only helper.
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["/usr/bin/sudo", "-n", "-u", "omnichat-runner", "--",
                     "/usr/bin/python3", "-I", "-B", identity, runner.active_run_id, str(os.geteuid()), "--started"],
                    capture_output=True, timeout=2,
                )
                sys.stdout.buffer.write(result.stdout)
                sys.stdout.flush()
                if result.returncode == 0:
                    break
            await asyncio.sleep(.1)
        else:
            raise RuntimeError("Could not verify the started Python Sentry before cancelling")
        assert runner.available and runner.active_run_id is not None
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise RuntimeError("Python already finished before cancellation")

    assert runner.available and runner.active_run_id is None
    await normal()
    print("PASS stopping live text Python released its slot only after settlement", flush=True)

    started = loop.time()
    try:
        await runner.run(started + 14, code=_HOLD)
    except RunnerError as failure:
        assert str(failure) == "Python timed out." and loop.time() - started <= 15, str(failure)
    else:
        raise RuntimeError("A long Python script was not stopped")
    await normal()
    print("PASS text Python stops over its runtime budget and runs again after cleanup", flush=True)


if __name__ == "__main__":
    _, helper = sys.argv
    asyncio.run(main(Path(helper)))
