"""Search and read earlier turns of one conversation, sharing one reply budget."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import json

from app.agent.prompts import tools as prompts
from app.agent.tools.contract import Completed, PreparedCall, ToolError, parse_arguments
from app.config import LIMITS


_SCOPE = {"type": "string", "enum": ["user", "assistant", "conversation", "tools", "all"],
          "description": prompts.HISTORY_SCOPE}


def _definition(name, description, **required):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "additionalProperties": False,
                       "properties": {**required, "scope": _SCOPE}, "required": list(required)},
    }}


_SEARCH = _definition(
    "search_history", prompts.SEARCH_HISTORY_DESCRIPTION,
    queries={"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string", "minLength": 1, "maxLength": 200},
             "description": prompts.HISTORY_QUERIES},
)
_READ = _definition(
    "read_history", prompts.READ_HISTORY_DESCRIPTION,
    from_turn={"type": "integer", "minimum": 0, "description": prompts.HISTORY_FROM},
    to_turn={"type": "integer", "minimum": 0, "description": prompts.HISTORY_TO},
)


def _entries(turn, scope):
    if scope in ("user", "conversation", "all"):
        yield "user", turn.user
    if scope in ("assistant", "conversation", "all"):
        yield "assistant", turn.assistant
    if scope in ("tools", "all"):
        for message in turn.messages:
            if message.get("tool_calls"):
                yield "call", message["tool_calls"]
            if message["role"] == "tool":
                yield "result", message


def _snippet(text, terms):
    folded = text.casefold()
    hit = min(((i, len(q)) for q in terms if (i := folded.find(q)) >= 0), default=None)
    if hit is None:
        return None
    start, size = hit
    if len(folded) != len(text):
        # A character such as ß can occupy two positions in the folded string.
        offset = 0
        for i, char in enumerate(text):
            offset += len(char.casefold())
            if offset > start:
                start = i
                break
    left = max(0, min(start - min(40, max(0, 200 - size)), len(text) - 200))
    return text[left:left + 200]


def _matches(turns, scope="conversation", queries=(), from_turn=0, to_turn=None):
    terms = [q.strip().casefold() for q in queries]
    end = len(turns) if to_turn is None else min(len(turns), to_turn + 1)
    for i in range(from_turn, end):
        turn = turns[i]
        if turn.status == "failed":
            continue
        row = {"position": i}
        for role, value in _entries(turn, scope):
            if terms:
                text = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) if role == "call"
                        else value["content"] if role == "result" else value)
                if snippet := _snippet(text, terms):
                    yield {"position": i, "role": role, "text": snippet}
            elif role in ("call", "result"):
                row.setdefault("tools", []).append(value)
            else:
                row[role] = value
        if not terms and len(row) > 1:
            if turn.status != "completed":
                row["status"] = turn.status
            yield row


def _lookup(turns, args):
    matches = []
    result = {"matches": matches, "total_matches": 0}
    left = 12 * 1024  # JSON array including brackets and separators.
    for row in _matches(turns, **args):
        result["total_matches"] += 1
        if left < 0:
            continue
        left -= len(json.dumps(row, ensure_ascii=False).encode()) + 2
        if left >= 0:
            matches.append(row)
        elif not matches:
            result["oversized_turn"] = row["position"]
    result["truncated"] = result["total_matches"] > len(matches)
    return result


@dataclass
class History:
    turns: tuple
    owned: Callable[[], bool]
    remaining: int = LIMITS.history_calls_per_reply

    def tools(self):
        return HistoryTool(self, _SEARCH), HistoryTool(self, _READ)


@dataclass
class HistoryTool:
    history: History
    definition: dict
    file_access = False

    @property
    def unavailable_reason(self):
        return None if self.history.remaining else prompts.HISTORY_EXHAUSTED

    def budget_status(self):
        return {"history_calls_remaining": self.history.remaining}

    def prepare(self, arguments, *, tool, users):
        if reason := self.unavailable_reason:
            raise ToolError(reason)
        self.history.remaining -= 1
        try:
            args = parse_arguments(arguments)
        except (ValueError, RecursionError):
            raise ToolError("Invalid history arguments.") from None
        if (args.keys() - self.definition["function"]["parameters"]["properties"].keys()
                or args.get("scope", "conversation") not in _SCOPE["enum"]):
            raise ToolError("Use only the listed history arguments and a valid scope.")
        if self.definition is _SEARCH:
            queries = args.get("queries")
            if (not isinstance(queries, list) or not 1 <= len(queries) <= 8
                    or any(not isinstance(q, str) or not q.strip() or len(q) > 200 for q in queries)):
                raise ToolError("Supply 1 to 8 literal queries of up to 200 characters each.")
        elif (any(type(args.get(k)) is not int for k in ("from_turn", "to_turn"))
              or not 0 <= args["from_turn"] <= args["to_turn"]):
            raise ToolError("Supply both from_turn and to_turn as inclusive, non-negative positions in order.")

        async def run():
            if not self.history.owned():
                raise ToolError("Chat no longer available.")
            result = await asyncio.to_thread(_lookup, self.history.turns, args)
            if not self.history.owned():
                raise ToolError("Chat no longer available.")
            return result

        return PreparedCall(run)

    def finish(self, result):
        return Completed(result)
