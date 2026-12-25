from dataclasses import dataclass, field
import json
from typing import Any, Literal

from app import prompts


@dataclass
class ChatTurn:
    messages: list[dict[str, Any]]
    model: str
    mode: str = "none"
    status: Literal["completed", "interrupted", "failed"] = "completed"
    id: int | None = None
    request_id: str | None = None
    public: bool = False
    error_code: str | None = None
    rounds: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> str:
        record = {"model": self.model, "mode": self.mode, "status": self.status,
                  "messages": self.messages, "rounds": self.rounds}
        if self.error_code:
            record["error_code"] = self.error_code
        return json.dumps(record, ensure_ascii=False, separators=(",", ":"))

    @property
    def tool_outcomes(self) -> list[dict[str, Any]]:
        return [tool for step in self.rounds for tool in step.get("tools", ()) if "outcome" in tool]

    @property
    def tool_activity(self) -> list[dict[str, Any]]:
        events, unstarted = {}, []
        for step in self.rounds:
            for tool in step.get("tools", ()):
                call = {"type": "tool_call", "round": step["number"], "id": tool["call_id"], "name": tool["name"]}
                for event in tool["activity"]:
                    data = {**call, **event}
                    events[data.pop("order")] = data
                if not tool["activity"]:
                    unstarted.append({**call, "status": "interrupted"})
        return [events[i] for i in range(len(events))] + unstarted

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

    def for_browser(self) -> dict[str, Any]:
        return {
            "user": self.user, "assistant": self.assistant, "model": self.model,
            "tool_activity": self.tool_activity, "status": self.status, "error_code": self.error_code,
            "id": self.id, "request_id": self.request_id, "files": self.files,
        }

    def history(self, mode: str) -> list[dict[str, Any]]:
        if self.status == "failed":
            return []
        history = [self.messages[0]]
        if mode in ("full", "placeholder"):
            outcomes = {o["call_id"]: o["outcome"] for o in self.tool_outcomes}
            bodies = {m["tool_call_id"]: m["content"] for m in self.messages if m["role"] == "tool"}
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
                    content = (bodies[key] if mode == "full"
                               else prompts.TOOL_PLACEHOLDER.format(status=outcomes[key]))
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
