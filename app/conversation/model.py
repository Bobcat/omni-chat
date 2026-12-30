from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Any, Literal

from app import prompts


def tool_event(number: int, tool: dict, status: str | None = None, *, payload=None, **details) -> dict:
    outcome = tool.get("outcome", "interrupted")
    if outcome.startswith("exit "):
        details["exit_code"] = int(outcome[5:])
    if tool.get("truncated"):
        details.update(truncated=True, stopped=outcome == "failed")
    if error := tool.get("error") or (payload and payload.get("error")):
        details["error"] = error
    if "query" in tool and payload and "results" in payload:
        details["sources"] = [{k: hit[k] for k in ("number", "title", "url")} for hit in payload["results"]]
    return {"type": "tool_call", "round": number, "id": tool["call_id"], "name": tool["name"],
            "status": status or (outcome if outcome in ("failed", "cancelled", "interrupted") else "completed"),
            **details}


@dataclass
class ChatTurn:
    messages: list[dict[str, Any]]
    model: str
    created_at: str = field(default_factory=lambda: datetime.now().astimezone().isoformat(timespec="seconds"))
    uploads: list[str] = field(default_factory=list)
    mode: str = "none"
    thinking: str | None = None
    reasoning_truncated: bool = False
    status: Literal["completed", "interrupted", "failed"] = "completed"
    id: int | None = None
    request_id: str | None = None
    public: bool = False
    error_code: str | None = None
    rounds: list[dict[str, Any]] = field(default_factory=list)
    transcript_access: bool | None = None
    placeholder_from: int = 0
    full_from: int | None = None
    context_window: int | None = None
    selection: dict | None = None

    def record(self) -> dict[str, Any]:
        record = {"created_at": self.created_at, "uploads": self.uploads,
                  "model": self.model, "mode": self.mode, "status": self.status,
                  "messages": self.messages, "rounds": self.rounds,
                  "reasoning_truncated": self.reasoning_truncated}
        if self.full_from is not None:
            record.update(placeholder_from=self.placeholder_from, full_from=self.full_from)
            if self.context_window:
                record["context_window"] = self.context_window
            if self.selection is not None:
                record["selection"] = self.selection
        if self.transcript_access is not None:
            record["transcript_access"] = self.transcript_access
        if self.thinking is not None:
            record["thinking"] = self.thinking
        if self.error_code:
            record["error_code"] = self.error_code
        return record

    def to_json(self, *, pretty: bool = False) -> str:
        return json.dumps(self.record(), ensure_ascii=False, indent=1 if pretty else None,
                          separators=None if pretty else (",", ":"))

    @property
    def tool_outcomes(self) -> list[dict[str, Any]]:
        return [tool for step in self.rounds for tool in step.get("tools", ()) if "outcome" in tool]

    @property
    def tool_activity(self) -> list[dict[str, Any]]:
        rows = []
        for step in self.rounds:
            if not (tools := step.get("tools")):
                continue
            index = step["assistant_message"]
            results = {m["tool_call_id"]: m["content"] for m in self.messages[index + 1:index + 1 + len(tools)]
                       if m["role"] == "tool"}
            for tool, call in zip(tools, self.messages[index]["tool_calls"]):
                details = {}
                if "query" in tool:
                    details.update(query=tool["query"], arguments=json.loads(call["function"]["arguments"]))
                body = results.get(tool["call_id"])
                if body and (details or tool.get("outcome") in ("failed", "cancelled")):
                    details["payload"] = json.loads(body)
                rows.append(tool_event(step["number"], tool, **details))
        return rows

    @property
    def user(self) -> str:
        return self.messages[0]["content"]

    @property
    def assistant(self) -> str:
        return "\n\n".join(m["content"] for m in self.messages if m["role"] == "assistant" and m["content"].strip())

    @property
    def files(self) -> str | None:
        states = {item.get("files") for item in self.tool_outcomes}
        return "unknown" if "unknown" in states else "changed" if "changed" in states else None

    def answer_notice(self) -> dict[str, bool]:
        last = self.rounds[-1] if self.rounds else {}
        index = last.get("assistant_message")
        if (self.status == "completed" and last.get("finish_reason") == "length"
                and index is not None and self.messages[index]["content"].strip()):
            return {"answer_truncated": True}
        return {}

    def for_browser(self) -> dict[str, Any]:
        return {
            "user": self.user, "uploads": self.uploads, "assistant": self.assistant, "model": self.model,
            "tool_activity": self.tool_activity, "status": self.status, "error_code": self.error_code,
            "id": self.id, "request_id": self.request_id, "files": self.files, **self.answer_notice(),
        }

    def history(self, mode: str, position: int | None = None) -> list[dict[str, Any]]:
        if self.status == "failed":
            return []
        history = [self.messages[0]]
        if mode in ("full", "placeholder", "auto"):
            outcomes = {o["call_id"]: o["outcome"] for o in self.tool_outcomes}
            bodies = {m["tool_call_id"]: (j, m["content"]) for j, m in enumerate(self.messages) if m["role"] == "tool"}
            pending = []
            for message in self.messages[1:]:
                if message["role"] != "assistant":
                    continue
                if message["content"].strip():
                    pending.append(message["content"])
                calls = [c for c in message.get("tool_calls", ()) if c["id"] in outcomes and c["id"] in bodies]
                if not calls:
                    continue
                history.append({"role": "assistant", "content": "\n\n".join(pending), "tool_calls": calls})
                pending.clear()
                for call in calls:
                    key = call["id"]
                    j, content = bodies[key]
                    if mode == "placeholder" or (mode == "auto" and len(content.encode()) > 500):
                        address = "" if position is None else prompts.RESULT_ADDRESS.format(turn=position, message=j)
                        content = prompts.TOOL_PLACEHOLDER.format(status=outcomes[key], address=address)
                    history.append({"role": "tool", "tool_call_id": key, "content": content})
            text = "\n\n".join(pending)
        else:
            text = self.assistant
        if self.status == "interrupted":
            text = f"{text.rstrip()}\n\n{prompts.INTERRUPTED_MARKER}".strip()
        if mode == "minimal" and self.tool_outcomes:
            summary = ", ".join(f"{'unknown_tool' if o.get('unknown') else o['name']} ({o['outcome']})"
                                for o in self.tool_outcomes)
            text = f"[Tools used: {summary}]\n\n{text}"
        history.append({"role": "assistant", "content": text})
        return history


class ChatJSON:
    """Encode completed turns once, then add the current turn at each round boundary."""

    _start, _end = b'{\n "turns": [', b'\n ]\n}'

    def __init__(self, turns: list[ChatTurn], *, limit: int | None = None):
        self.limit = limit
        self._prefix = bytearray(self._start)
        for turn in turns:
            if not self._append(self._prefix, turn.record()):
                self._prefix = None
                break

    def _append(self, data: bytearray, record: dict, offset: int = 0) -> bool:
        data.extend(b'\n  ' if offset + len(data) == len(self._start) else b',\n  ')
        for part in json.JSONEncoder(ensure_ascii=False, indent=1).iterencode(record):
            chunk = part.replace("\n", "\n  ").encode()
            if self.limit is not None and offset + len(data) + len(chunk) + len(self._end) > self.limit:
                return False
            data.extend(chunk)
        return True

    def render(self, active: ChatTurn | None = None) -> bytes | None:
        if self._prefix is None:
            return None
        tail = bytearray()
        if active and not self._append(tail, {**active.record(), "status": "in_progress"}, len(self._prefix)):
            return None
        tail.extend(b']\n}' if not tail and self._prefix == self._start else self._end)
        size = len(self._prefix) + len(tail)
        return b"".join((self._prefix, tail)) if self.limit is None or size <= self.limit else None


class TurnReasoning:
    """Keep the first and last 32 KiB across all model rounds."""

    HALF = 32 * 1024

    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, step: dict, text: str) -> None:
        if not text:
            return
        data = text.encode("utf-8")
        step.setdefault("reasoning", {"original_bytes": 0})["original_bytes"] += len(data)
        self.total += len(data)
        take = min(len(data), self.HALF - len(self.head))
        self.head.extend(data[:take])
        suffix = data[max(take, len(data) - self.HALF):]
        del self.tail[:max(0, len(self.tail) + len(suffix) - self.HALF)]
        self.tail.extend(suffix)

    def finish(self, turn: ChatTurn) -> None:
        turn.reasoning_truncated = self.total > 2 * self.HALF
        tail_start = self.total - len(self.tail)
        start = 0
        for step in turn.rounds:
            if "reasoning" not in step:
                continue
            record = step["reasoning"]
            end = start + record["original_bytes"]
            head = self.head[start:end]
            tail = self.tail[max(0, start - tail_start):max(0, end - tail_start)]
            # Rejoin intact rounds before decoding. Only the two cut points can split a character.
            if len(head) + len(tail) == record["original_bytes"]:
                head.extend(tail)
                tail.clear()
            record.update(head=head.decode("utf-8", "ignore"), tail=tail.decode("utf-8", "ignore"))
            start = end
