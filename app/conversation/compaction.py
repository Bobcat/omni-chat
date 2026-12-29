"""Estimate request size and select older results and turns to shorten."""

from dataclasses import dataclass, field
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


def message_tokens(messages, estimate=tokens) -> int:
    return sum(estimate(m["content"]) + encoded({**m, "content": ""}) for m in messages)


def prose_tokens(text: str) -> int:
    # Long prose with few digits and punctuation can cost more than the mixed tool/text estimate.
    return max(tokens(text), (len(text.encode()) + 3) // 4)


def _previous_size(previous: ChatTurn, header: int) -> int | None:
    if previous.status != "completed" or not previous.rounds:
        return None
    last = previous.rounds[-1]
    measured = last.get("metrics", {})
    if not measured.get("engine_prompt_tokens") or "engine_output_tokens" not in measured:
        return None
    size = measured["engine_prompt_tokens"] + measured["engine_output_tokens"]
    # Subtract only reasoning included in the measured prompt and its completion.
    rounds = [last] if last.get("prior_reasoning_omitted") else previous.rounds
    for step in rounds:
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
        if (old.model == current.model and next_size and not following.get("prior_reasoning_omitted")
                and usage.get("engine_prompt_tokens")
                and "engine_output_tokens" in usage and step["status"] == "completed"
                and "header_tokens" in step and step["header_tokens"] == following.get("header_tokens")
                and usage.get("engine_context_window", old.context_window) == current.context_window):
            before = next_size - usage["engine_prompt_tokens"] - usage["engine_output_tokens"]
        if not before or before <= 0:
            before = sum(tokens(bodies[k]) for k in keys)
        saved += before - sum(tokens(short[k]) for k in keys)
    return saved


def history_notice(linked: bool) -> str:
    return prompts.HISTORY_OMITTED + ("" if linked else prompts.HISTORY_UNAVAILABLE) + "\n"


def _exchange(turns, i, shorten, linked):
    turn = turns[i]
    question, answer = turn.history("minimal")
    if shorten:
        # Keep the tool outcomes and interruption marker outside the text we shorten.
        text = turn.assistant.strip()
        first, _, rest = text.partition("\n\n")
        middle, _, last = rest.rpartition("\n\n")
        address = prompts.ANSWER_ADDRESS.format(turn=i)
        if prose_tokens(middle) > prose_tokens(prompts.ANSWER_OMITTED.format(address=address)):
            marker = prompts.ANSWER_OMITTED.format(address=address if linked else "")
            answer["content"] = answer["content"].replace(text, f"{first}\n\n{marker}\n\n{last}", 1)
    return question, answer


def selected_history(turns, selection, linked):
    if not selection:
        return []
    messages = [m for i in selection["positions"]
                for m in _exchange(turns, i, i < selection["shortened_before"], linked)]
    messages[0] = {**messages[0], "content": prompts.HISTORY_START + messages[0]["content"]}
    messages[-1]["content"] += "\n\n" + prompts.HISTORY_END
    return messages


def fit_selection(turns, positions, rooms):
    # Budget for file pointers even when the snapshot is currently unavailable.
    budget = max(rooms.values())
    costs = {i: message_tokens(_exchange(turns, i, False, True), prose_tokens) for i in sorted(positions)}
    labels = prose_tokens(prompts.HISTORY_START) + prose_tokens(prompts.HISTORY_END) + 2
    used = sum(costs.values()) + labels
    shortened = 0
    for i, size in costs.items():
        if used <= budget:
            break
        short = message_tokens(_exchange(turns, i, True, True), prose_tokens)
        if short < size:
            costs[i] = short
            used -= size - short
            shortened = i + 1
    for i in list(costs):
        if used <= budget:
            break
        used -= costs.pop(i)
    # Take the earliest cut that fits. Everything from that point already appears in history.
    cuts = iter(rooms)
    cut = next(cuts)
    kept, used = [], labels
    for i, size in costs.items():
        if i >= cut:
            break
        kept.append(i)
        used += size
        while used > rooms[cut]:
            cut = next(cuts)
    return cut, {"positions": kept, "shortened_before": min(cut, shortened)} if kept else None


@dataclass
class Plan:
    """The notice-only bounds and available selection tokens at each possible cut."""
    bounds: tuple[int, int]
    selection: dict | None = None
    since: int = 0
    rooms: dict[int, int] = field(default_factory=dict)


def compact(turns: list[ChatTurn], turn: ChatTurn, active: list[dict], header: int,
            reserve: int, linked: bool, *, retry: bool = False) -> Plan:
    """Choose history boundaries and room for selected exchanges within the target."""
    window = turn.context_window
    eligible = [i for i, t in enumerate(turns) if t.status != "failed"]
    previous = turn if retry else (turns[eligible[-1]] if eligible else None)
    size = selection = None
    start = full = 0
    lookup = tokens(prompts.CHAT_JSON_INSTRUCTIONS) if linked else 0
    if (previous and previous.mode == "auto" and previous.full_from is not None
            and previous.model == turn.model and previous.context_window == window):
        start, full = previous.placeholder_from, previous.full_from
        if start:
            selection = previous.selection
            for i in reversed(eligible):
                old = turns[i]
                if (selection or old.placeholder_from != start or old.model != turn.model
                        or old.context_window != window):
                    break
                selection = old.selection
        if not retry:
            if full:
                header += lookup
            last = previous.rounds[-1] if previous.rounds else {}
            state = last.get("transcript", {}).get("state")
            if not full or state is None or (state == "available") == linked:
                size = _previous_size(previous, header)
    original = Plan((start, full), selection, start)
    if not eligible or not (window or retry):
        return original
    notice = tokens(history_notice(linked))
    kept = message_tokens(selected_history(turns, selection, linked), prose_tokens)
    if size is None:
        size = header + kept + (notice if start else 0) + sum(
            message_tokens(turns[i].history("auto" if i < full else "full", i if linked else None))
            for i in eligible if i >= start)
    size += message_tokens(active)
    ceiling = window - reserve if window else size
    if not retry and size <= min(ceiling, window * LIMITS.compaction_trigger_pct // 100):
        return original
    target = min(ceiling, size // 2 if retry else window * LIMITS.compaction_target_pct // 100)
    remaining = size + (0 if full else lookup)
    protected = eligible[-2] if len(eligible) >= 2 else eligible[0]
    # When the input cannot fit, try even the recent results before removing exchanges.
    for i in eligible:
        if remaining <= target or (i >= protected and not retry and size <= ceiling):
            break
        if i >= full and (saving := _saving(turns[i], turn, i if linked else None)) > 0:
            remaining -= saving
            full = i + 1
    since = start
    rooms = {}
    for i in eligible:
        if i < start:
            continue
        recent = i >= protected and not retry
        if (recent and remaining <= ceiling) or (remaining <= target and (retry or start == since)):
            break
        if start == since:
            remaining -= kept
            if not start:
                remaining += notice
        remaining -= message_tokens(turns[i].history("auto" if i < full else "full", i if linked else None))
        start = i + 1
        if not retry and remaining <= target:
            rooms[start] = min(window // 8, target - remaining)
            if rooms[start] == window // 8:
                break
    if remaining >= size:
        return original
    start = next(iter(rooms), start)
    return Plan((start, max(full, start)), selection, since, rooms)
