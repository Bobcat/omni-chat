"""Time the phase 3 writer with 400 synthetic records near the sandbox limit."""

import asyncio
import json
from statistics import median
from time import perf_counter

from app.conversation.model import ChatJSON, ChatTurn


LIMIT = 8 << 20


def sample():
    history = []
    for i in range(400):
        text = f"Ronde {i} " + "één " * 3375
        history.append(ChatTurn([
            {"role": "user", "content": "Hoeveel?"},
            {"role": "assistant", "content": "Eén."},
        ], "local", created_at="2026-12-25T10:00:00+01:00", rounds=[{
            "number": 1, "assistant_message": 1, "status": "completed",
            "reasoning": {"original_bytes": len(text.encode()), "head": text, "tail": ""},
        }]))
    return history, ChatTurn([{"role": "user", "content": "Nog eens?"}], "local")


async def measure(fn, threaded):
    # A timer due after 1 ms reports how late it ran, including the final tick.
    worst = 0

    async def run():
        start = perf_counter()
        data = await asyncio.to_thread(fn) if threaded else fn()
        return data, (perf_counter() - start) * 1000

    task = asyncio.create_task(run())
    while not task.done():
        deadline = perf_counter() + 0.001
        await asyncio.sleep(0.001)
        worst = max(worst, perf_counter() - deadline)
    data, elapsed = task.result()
    return data, elapsed, worst * 1000


async def main():
    history, active = sample()
    expected = json.dumps({"turns": [turn.record() for turn in history]
                           + [{**active.record(), "status": "in_progress"}]}, indent=1, ensure_ascii=False).encode()
    assert len(expected) <= LIMIT
    print(f"{len(expected):,} bytes")
    writer = ChatJSON(history, limit=LIMIT)
    for name, fn in [
        ("rebuild", lambda: ChatJSON(history, limit=LIMIT).render(active)),
        ("reuse", lambda: writer.render(active)),
    ]:
        for threaded in (False, True):
            times, lags = [], []
            for i in range(21):
                data, total, lag = await measure(fn, threaded)
                assert data == expected
                if i:
                    times.append(total)
                    lags.append(lag)
            print(name, "thread" if threaded else "inline", f"median {median(times):.2f} ms",
                  f"median peak delay {median(lags):.2f} ms, worst {max(lags):.2f} ms")


if __name__ == "__main__":
    asyncio.run(main())
