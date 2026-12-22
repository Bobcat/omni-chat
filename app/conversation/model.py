from dataclasses import dataclass, field
from typing import Any, TypedDict


class ToolOutcome(TypedDict):
    name: str
    outcome: str


@dataclass(frozen=True)
class ChatTurn:
    user: str
    assistant: str
    model: str
    tool_activity: list[dict[str, Any]]
    interrupted: bool = False
    id: int | None = None
    request_id: str | None = None
    tool_outcomes: list[ToolOutcome] = field(default_factory=list)

    def for_browser(self) -> dict[str, Any]:
        return {
            "user": self.user, "assistant": self.assistant, "model": self.model,
            "tool_activity": self.tool_activity, "interrupted": self.interrupted,
            "id": self.id, "request_id": self.request_id,
        }
