from asyncio import Event
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol


class ToolError(RuntimeError):
    def __init__(self, message: str, *, diagnostic: str | None = None, cancelled: bool = False,
                 files: str | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic
        self.files = files
        self.outcome = "cancelled" if cancelled else "failed"


class MalformedToolArguments(ToolError):
    pass


@dataclass(frozen=True)
class Completed:
    payload: dict[str, Any]
    activity: dict[str, Any] = field(default_factory=dict)
    outcome: str = "succeeded"


@dataclass(frozen=True)
class PreparedCall:
    run: Callable[[float], Awaitable[Any]]
    activity: dict[str, Any] = field(default_factory=dict)
    ready: Event | None = None
    save_started: Event | None = None


class ReplyTool(Protocol):
    definition: dict[str, Any]
    file_access: bool

    @property
    def available(self) -> bool: ...

    def prepare(self, arguments: str) -> PreparedCall: ...

    def finish(self, result: Any) -> Completed: ...
