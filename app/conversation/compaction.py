"""Estimate request size and select earlier tool results to omit."""

import json
import re

from app import prompts
from app.config import LIMITS
from app.conversation.model import ChatTurn


def tokens(text: str) -> int:
    units = len(re.findall(r"\d|[^\w \t]{1,2}", text))
    return (len(text.encode()) + 4 * units + 4) // 5


def encoded(value) -> int:
    return tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def message_tokens(messages) -> int:
    return sum(tokens(m["content"]) + encoded({**m, "content": ""}) for m in messages)


def _previous_size(previous: ChatTurn, header: int) -> int | None:
    if previous.status != "completed" or not previous.rounds:
        return None
    last = previous.rounds[-1]
    measured = last.get("metrics", {})
    if not measured.get("engine_prompt_tokens") or "engine_output_tokens" not in measured:
        return None
    size = measured["engine_prompt_tokens"] + measured["engine_output_tokens"]
    for step in previous.rounds:
        if step["status"] != "completed":
            continue
        usage = step.get("metrics", {})
        count = usage.get("engine_reasoning_tokens")
        if not count:
            count = (step.get("reasoning", {}).get("original_bytes", 0) + 3) // 4
            count = min(count, usage.get("engine_output_tokens", count))
        size -= count
    return size + header - last.get("header_tokens", header)


def _saving(old: ChatTurn, current: ChatTurn, position: int | None) -> int:
    bodies = {m["tool_call_id"]: m["content"] for m in old.messages if m["role"] == "tool"}
    if not bodies:
        return 0
    short = {m["tool_call_id"]: m["content"] for m in old.history("auto", position) if m["role"] == "tool"}
    saved = 0
    for i, step in enumerate(old.rounds):
        keys = [t["call_id"] for t in step.get("tools", ()) if t["call_id"] in short]
        if not any(short[k] != bodies[k] for k in keys):
            continue
        # The prompt difference spans the entire batch, including any small results.
        usage = step.get("metrics", {})
        following = old.rounds[i + 1] if i + 1 < len(old.rounds) else {}
        next_size = following.get("metrics", {}).get("engine_prompt_tokens")
        before = None
        if (old.model == current.model and next_size and usage.get("engine_prompt_tokens")
                and "engine_output_tokens" in usage and step["status"] == "completed"
                and "header_tokens" in step and step["header_tokens"] == following.get("header_tokens")
                and usage.get("engine_context_window", old.context_window) == current.context_window):
            before = next_size - usage["engine_prompt_tokens"] - usage["engine_output_tokens"]
        if not before or before <= 0:
            before = sum(tokens(bodies[k]) for k in keys)
        saved += before - sum(tokens(short[k]) for k in keys)
    return saved


def compact(turns: list[ChatTurn], turn: ChatTurn, active: list[dict], header: int,
            reserve: int, linked: bool, *, retry: bool = False) -> int:
    """Return the first Full turn without changing saved or live records."""
    window = turn.context_window
    eligible = [i for i, t in enumerate(turns) if t.status != "failed"]
    previous = turns[eligible[-1]] if eligible else None
    size = None
    start = turn.full_from if retry else 0
    if not retry:
        if (previous and previous.mode == "auto" and previous.full_from is not None
                and previous.model == turn.model and previous.context_window == window):
            start = previous.full_from
            if start and linked:
                header += tokens(prompts.CHAT_JSON_INSTRUCTIONS)
            last = previous.rounds[-1] if previous.rounds else {}
            state = last.get("transcript", {}).get("state")
            if not start or state is None or (state == "available") == linked:
                size = _previous_size(previous, header)
        if not window:
            return start
    if not any(m["role"] == "tool" for i in eligible if i >= start for m in turns[i].messages):
        return start
    if size is None:
        size = header + sum(message_tokens(turns[i].history(
            "auto" if i < start else "full", i if linked else None)) for i in eligible)
    size += message_tokens(active)
    ceiling = window - reserve if window else size
    if not retry and size <= min(ceiling, window * LIMITS.compaction_trigger_pct // 100):
        return start
    target = min(ceiling, size // 2 if retry else window * LIMITS.compaction_target_pct // 100)
    remaining, boundary = size, start
    for i in eligible:
        if i < start:
            continue
        if remaining <= target or (not retry and i in eligible[-2:] and remaining <= ceiling):
            break
        saving = _saving(turns[i], turn, i if linked else None)
        remaining -= saving
        if saving > 0:
            if linked and not boundary:
                remaining += tokens(prompts.CHAT_JSON_INSTRUCTIONS)
            boundary = i + 1
    return boundary if remaining < size else start
