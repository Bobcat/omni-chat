"""Estimate request size and select older results and turns to shorten."""

from bisect import bisect_left
from dataclasses import dataclass, field

from app.agent.history.render import history_notice, selected_exchange, selected_history, turn_history
from app.agent.history.tokens import message_tokens, prose_tokens, tokens
from app.agent.prompts import history as prompts
from app.chats.turns import ChatTurn
from app.config import LIMITS


def _previous_size(previous: ChatTurn, header: int) -> int | None:
    if previous.status != "completed" or not previous.rounds:
        return None
    # A live continuation request is absent from the next turn's history.
    if previous.continued_after_limit:
        return None
    last = previous.rounds[-1]
    if "image" in last:
        return None  # The image bound is not a measured token count.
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
    short = {m["tool_call_id"]: m["content"] for m in turn_history(old, "auto", position) if m["role"] == "tool"}
    saved = 0
    for i, step in enumerate(old.rounds):
        keys = [t["call_id"] for t in step.get("tools", ()) if "outcome" in t and t["call_id"] in short]
        if not any(short[k] != bodies[k] for k in keys):
            continue
        # The prompt difference spans the entire batch, including any small results.
        usage = step.get("metrics", {})
        following = old.rounds[i + 1] if i + 1 < len(old.rounds) else {}
        next_size = following.get("metrics", {}).get("engine_prompt_tokens")
        before = None
        if (old.model == current.model and next_size and not following.get("prior_reasoning_omitted")
                and step.get("image") == following.get("image")
                and usage.get("engine_prompt_tokens")
                and "engine_output_tokens" in usage and step["status"] == "completed"
                and "header_tokens" in step and step["header_tokens"] == following.get("header_tokens")
                and usage.get("engine_context_window", old.context_window) == current.context_window):
            before = next_size - usage["engine_prompt_tokens"] - usage["engine_output_tokens"]
        if not before or before <= 0:
            before = sum(tokens(bodies[k]) for k in keys)
        saved += before - sum(tokens(short[k]) for k in keys)
    return saved


def fit_selection(turns, positions, rooms):
    # Prefix costs include possible file pointers. Only positions before a cut count against it.
    stop = max(rooms)
    ids = sorted(i for i in positions if i < stop)
    full, short, saved = [0], [0], [0]
    for i in ids:
        full.append(full[-1] + message_tokens(selected_exchange(turns, i, False, True), prose_tokens))
        short.append(short[-1] + message_tokens(selected_exchange(turns, i, True, True), prose_tokens))
        saved.append(full[-1] - short[-1])
    labels = prose_tokens(prompts.HISTORY_START) + prose_tokens(prompts.HISTORY_END) + 2

    def loss(cut):
        n = bisect_left(ids, cut)
        room = max(0, rooms[cut] - labels)
        # Drop only if shortening every answer would still leave too little room.
        drop = bisect_left(short, short[n] - room)
        trim = bisect_left(saved, full[n] - short[drop] - room, drop, n + 1)
        return drop, trim, cut, n

    drop, trim, cut, n = min(map(loss, rooms))
    return cut, {"positions": ids[drop:n], "shortened_before": ids[trim - 1] + 1 if trim > drop else 0}


@dataclass
class Plan:
    """The notice-only bounds and available selection tokens at each possible cut."""
    bounds: tuple[int, int]
    source: ChatTurn | None = None
    rooms: dict[int, int] = field(default_factory=dict)
    selection_error: str | None = None

    @property
    def selection(self):
        if self.source and self.source.placeholder_from == self.bounds[0]:
            return self.source.selection


def compact(turns: list[ChatTurn], turn: ChatTurn, active: list[dict], header: int,
            reserve: int, linked: bool, *, retry: bool = False) -> Plan:
    """Choose history boundaries and room for selected exchanges within the target."""
    window = turn.context_window
    eligible = [i for i, t in enumerate(turns) if t.status != "failed"]
    previous = turn if retry else (turns[eligible[-1]] if eligible else None)
    size = None
    start = full = 0
    lookup = tokens(prompts.CHAT_JSON_INSTRUCTIONS) if linked else 0
    if (previous and previous.mode == "auto" and previous.full_from is not None
            and previous.model == turn.model and previous.context_window == window):
        start, full = previous.placeholder_from, previous.full_from
        if not retry:
            if full:
                header += lookup
            last = previous.rounds[-1] if previous.rounds else {}
            state = last.get("transcript", {}).get("state")
            if not full or state is None or (state == "available") == linked:
                size = _previous_size(previous, header)
    source = turn if retry and turn.selection else next(
        (turns[i] for i in reversed(eligible) if turns[i].selection), None)
    original = Plan((start, full))
    if (source and source.placeholder_from == start and source.model == turn.model
            and source.context_window == window):
        original.source = source
    if not eligible or not (window or retry):
        return original
    notice = tokens(history_notice(linked))

    def cost(i):
        return message_tokens(turn_history(turns[i], "auto" if i < full else "full", i if linked else None))

    kept = message_tokens(selected_history(turns, original.selection, linked), prose_tokens)
    if kept:
        kept += prose_tokens(prompts.HISTORY_END)
    if size is None:
        size = header + kept + (notice if start else 0) + sum(cost(i) for i in eligible if i >= start)
    size += message_tokens(active)
    ceiling = window - reserve if window else size
    if not retry and size <= min(ceiling, window * LIMITS.compaction_trigger_pct // 100):
        return original
    target = min(ceiling, size // 2 if retry else window * LIMITS.compaction_target_pct // 100)
    remaining = size + (0 if full else lookup)
    protected = eligible[-2] if len(eligible) >= 2 else eligible[0]
    # Protect recent results only if the pair leaves room for earlier decisions.
    older = kept + sum(cost(i) for i in eligible if start <= i < protected)
    pair = remaining - older
    limit = target - window // 8 if older and window else ceiling
    for i in eligible:
        if remaining <= target or (i >= protected and not retry and pair <= limit):
            break
        if i >= full and (saving := _saving(turns[i], turn, i if linked else None)) > 0:
            remaining -= saving
            if i >= protected:
                pair -= saving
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
        remaining -= cost(i)
        start = i + 1
        if not retry and remaining <= target:
            rooms[start] = min(window // 8, target - remaining)
            if rooms[start] == window // 8:
                break
    if remaining >= size:
        return original
    start = next(iter(rooms), start)
    return Plan((start, max(full, start)), source if rooms else original.source, rooms)
