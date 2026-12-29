"""Ask the resident model for positions. Only original exchanges go to the reader."""

import asyncio
import json

from app import prompts
from app.conversation.compaction import Plan, fit_selection, prose_tokens
from app.conversation.model import ChatTurn
from app.upstreams.llm.client import LLMPool, PoolError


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
    # Leave room for the template, schema, instructions and 900 output tokens.
    limit = window - 1536
    previous = next((i for i in reversed(range(start)) if turns[i].status != "failed"), start)
    batch = {}
    used = 0
    for i in range(previous, stop):
        if turns[i].status == "failed":
            continue
        row = _row(turns[i], i)
        cost = prose_tokens(row) + 1
        if batch and (used + cost > limit or len(batch) >= 128):
            if len(batch) == 1:
                raise ValueError("The pair does not fit")
            yield batch
            last = next(reversed(batch))
            batch = {last: batch[last]}
            used = prose_tokens(batch[last]) + 1
        if used + cost > limit:
            raise ValueError("Exchange too large")
        batch[i] = row
        used += cost
    if batch:
        yield batch


async def select_history(pool: LLMPool, turns: list[ChatTurn], plan: Plan, temporary: bool) -> dict | None:
    if plan.bounds[0] == plan.since:
        return plan.selection
    if not any(plan.rooms.values()):
        return None
    positions = set(plan.selection["positions"]) if plan.selection else set()
    try:
        async with asyncio.timeout(3):
            window = await pool.selector_window(temporary)
            if not window:
                return None
            batches = await asyncio.to_thread(lambda: list(_batches(turns, plan.since, max(plan.rooms), window)))
            for batch in batches:
                text = "[" + ",".join(batch.values()) + "]\n\n" + prompts.HISTORY_SELECTION_TASK
                ids = await pool.select_positions(prompts.HISTORY_SELECTION_INSTRUCTIONS, text)
                if not set(ids) <= batch.keys():
                    return None
                positions.update(ids)
            cut, selection = await asyncio.to_thread(fit_selection, turns, positions, plan.rooms)
            plan.bounds = cut, max(cut, plan.bounds[1])
            return selection
    except (TimeoutError, PoolError, ValueError):
        return None
