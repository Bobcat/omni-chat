"""Ask the resident model for positions. Only original exchanges go to the reader."""

import asyncio
import json

from app.agent.history.compaction import Plan, fit_selection
from app.agent.history.tokens import prose_tokens
from app.agent.prompts import history as prompts
from app.chats.turns import ChatTurn
from app.upstreams.llm.client import LLMPool, PoolError

# Allow for the template, schema, instructions and 900 output tokens.
SELECTOR_RESERVE = 1536


def _row(turn: ChatTurn, position: int) -> str:
    data = {"position": position, "user": turn.user}
    if turn.uploads:
        data["uploads"] = turn.uploads
    if tools := turn.tool_outcomes:
        data["tools"] = [f"{t['name']} ({t['outcome']})" for t in tools]
    if turn.status == "interrupted":
        data["interrupted"] = True
    if turn.answer_notice():
        data["truncated"] = True
    last = turn.rounds[-1] if turn.rounds else {}
    if not last.get("tools") and (index := last.get("assistant_message")) is not None:
        data["answer"] = turn.messages[index]["content"]
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _batches(turns, start, stop, window):
    limit = window - SELECTOR_RESERVE
    previous = next((i for i in reversed(range(start)) if turns[i].status != "failed"), start)
    batch = {}
    used = 0
    for i in range(previous, stop):
        if turns[i].status == "failed":
            continue
        row = _row(turns[i], i)
        cost = prose_tokens(row) + 1
        if cost > limit:
            continue
        if used + cost > limit or len(batch) >= 128:
            last = next(reversed(batch))
            if last >= start:
                yield batch
            # Keep the overlap only if both exchanges fit together.
            used = prose_tokens(batch[last]) + 1
            batch = {last: batch[last]}
            if used + cost > limit:
                batch, used = {}, 0
        batch[i] = row
        used += cost
    if batch and next(reversed(batch)) >= start:
        yield batch


async def select_history(pool: LLMPool, turns: list[ChatTurn], plan: Plan, temporary: bool) -> dict | None:
    if not plan.rooms:
        return plan.selection
    if not any(plan.rooms.values()):
        return None
    # Resume at the last successful selection, including any gaps after a failed attempt.
    start = plan.source.placeholder_from if plan.source else 0
    positions = set(plan.source.selection["positions"]) if plan.source else set()
    stop = max(plan.rooms)
    try:
        if start < stop:
            window = await asyncio.wait_for(pool.selector_window(temporary), 3)
            if not window or window <= SELECTOR_RESERVE:
                plan.selection_error = "selector_unavailable" if not window else "selector_window_too_small"
                return None
            batches = await asyncio.to_thread(lambda: list(_batches(turns, start, stop, window)))
            for batch in batches:
                text = "[" + ",".join(batch.values()) + "]\n\n" + prompts.HISTORY_SELECTION_TASK
                async with asyncio.timeout(3):
                    ids = await pool.select_positions(prompts.HISTORY_SELECTION_INSTRUCTIONS, text)
                if not set(ids) <= batch.keys():
                    plan.selection_error = "invalid_positions"
                    return None
                positions.update(ids)
        cut, selection = await asyncio.to_thread(fit_selection, turns, positions, plan.rooms)
        plan.bounds = cut, max(cut, plan.bounds[1])
        return selection
    except (TimeoutError, PoolError) as exc:
        plan.selection_error = "timeout" if isinstance(exc, TimeoutError) else "pool_error"
        return None
