from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ChatTurn:
    user: str
    assistant: str
    model: str
    tool_activity: list[dict[str, Any]]
    interrupted: bool = False
    id: int | None = None
    file_ids: tuple[str, ...] = ()
    request_id: str | None = None
