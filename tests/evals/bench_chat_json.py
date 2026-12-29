"""Time the phase 3 writer on synthetic chats near the sandbox limit."""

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


def tool_turn(size):
    messages = [{"role": "user", "content": "Maak het bestand."}]
    rounds = []
    for i in range(8):
        call = {"id": str(i), "type": "function", "function": {
            "name": "bash", "arguments": json.dumps({"command": f"python3 -c \"print('x' * {size})\""})}}
        rounds.append({"number": i + 1, "assistant_message": len(messages), "status": "completed",
                       "finish_reason": "tool_calls", "tools": [{
                           "call_id": str(i), "name": "bash", "outcome": "succeeded",
                           "files": "unchanged", "truncated": False, "wait_ms": 4, "run_ms": 11}]})
        messages.extend([
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": str(i), "content": json.dumps({"stdout": "x" * size})},
        ])
    rounds.append({"number": 9, "assistant_message": len(messages), "status": "completed", "finish_reason": "stop"})
    messages.append({"role": "assistant", "content": "Klaar."})
    return ChatTurn(messages, "local", rounds=rounds)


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


async def benchmark(history, active):
    turns = [json.loads(turn.to_json()) for turn in history]
    turns.append({**json.loads(active.to_json()), "status": "in_progress"})
    expected = json.dumps({"turns": turns}, indent=1, ensure_ascii=False).encode()
    assert 8_250_000 <= len(expected) <= LIMIT
    print(f"{len(history)} completed turns, {len(expected):,} bytes")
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


async def main():
    history, active = sample()
    await benchmark(history, active)
    for size, count in [(4096, 214), (200, 1080)]:
        print(f"8 calls per turn, {size} bytes of stdout per call")
        await benchmark([tool_turn(size) for _ in range(count)], active)


if __name__ == "__main__":
    asyncio.run(main())
