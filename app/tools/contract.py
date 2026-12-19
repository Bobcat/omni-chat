from asyncio import Event
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol


class ToolError(RuntimeError):
    def __init__(self, message: str, *, diagnostic: str | None = None):
        super().__init__(message)
        self.diagnostic = diagnostic


class MalformedToolArguments(ToolError):
    pass


@dataclass(frozen=True)
class Completed:
    payload: dict[str, Any]
    activity: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Deferred:
    job_id: str
    state: str


@dataclass(frozen=True)
class PreparedCall:
    run: Callable[[float], Awaitable[Any]]
    activity: dict[str, Any] = field(default_factory=dict)
    retain_in_model_history: bool = False
    ready: Event | None = None


class ReplyTool(Protocol):
    definition: dict[str, Any]

    @property
    def available(self) -> bool: ...

    def instructions(self, offered: bool) -> str:
        return ""

    def prepare(self, arguments: str) -> PreparedCall: ...

    def finish(self, result: Any) -> Completed | Deferred: ...
