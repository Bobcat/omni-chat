from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict

from app import prompts


class ToolOutcome(TypedDict):
    name: str
    outcome: str
    call_id: NotRequired[str]
    round: NotRequired[int]
    files: NotRequired[str]


@dataclass
class ChatTurn:
    messages: list[dict[str, Any]]
    model: str
    tool_activity: list[dict[str, Any]] = field(default_factory=list)
    status: Literal["completed", "interrupted", "failed"] = "completed"
    id: int | None = None
    request_id: str | None = None
    mode: str | None = None
    public: bool = False
    error_code: str | None = None
    tool_outcomes: list[ToolOutcome] = field(default_factory=list)
    rounds: list[dict[str, Any]] = field(default_factory=list)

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
            outcomes = {o["call_id"]: o["outcome"] for o in self.tool_outcomes if "call_id" in o}
            bodies = {m["tool_call_id"]: m["content"] for m in self.messages if m["role"] == "tool"}
            pending = []
            for message in self.messages[1:]:
                if message["role"] != "assistant":
                    continue
                if message["content"].strip():
                    pending.append(message["content"])
                calls = [c for c in message.get("tool_calls", ()) if c["id"] in outcomes]
                if not calls:
                    continue
                history.append({"role": "assistant", "content": "\n\n".join(pending), "tool_calls": calls})
                pending.clear()
                for call in calls:
                    key = call["id"]
                    content = (bodies[key] if mode == "full" and key in bodies
                               else prompts.TOOL_PLACEHOLDER.format(status=outcomes[key]))
                    history.append({"role": "tool", "tool_call_id": key, "content": content})
            text = "\n\n".join(pending)
        else:
            text = self.assistant
        if self.status == "interrupted":
            text = f"{text.rstrip()}\n\n{prompts.INTERRUPTED_MARKER}".strip()
        if mode == "minimal" and self.tool_outcomes:
            summary = ", ".join(f"{o['name']} ({o['outcome']})" for o in self.tool_outcomes)
            text = f"[Tools used: {summary}]\n\n{text}"
        history.append({"role": "assistant", "content": text})
        return history
