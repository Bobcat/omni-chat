"""Define how the reply loop prepares, runs and reports tool calls."""

from asyncio import Future
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
from time import monotonic
from typing import Any, Protocol


class ToolError(RuntimeError):
    def __init__(self, message: str, *, cancelled: bool = False,
                 files: str | None = None):
        super().__init__(message)
        self.files = files
        self.outcome = "cancelled" if cancelled else "failed"


class MalformedToolArguments(ToolError):
    pass


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate tool argument")
    return fields


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def parse_arguments(arguments: str) -> dict[str, Any]:
    fields = json.loads(arguments, object_pairs_hook=_unique_fields, parse_constant=_reject_json_constant)
    if not isinstance(fields, dict):
        raise ValueError("Expected a JSON object")
    return fields


@dataclass(frozen=True)
class Completed:
    payload: dict[str, Any]
    outcome: str = "succeeded"


@dataclass
class PreparedCall:
    run: Callable[[], Awaitable[Any]]
    activity: dict[str, Any] = field(default_factory=dict)
    ready: Future[float] | None = None
    publication: str | None = None
    file_changes: dict | None = None
    chat_json: bytes | None = field(default=None, repr=False)

    async def timed_run(self, tool: dict, chat_json: bytes | None = None) -> Any:
        self.chat_json = chat_json
        start = monotonic()
        try:
            return await self.run()
        finally:
            self.chat_json = None
            end = monotonic()
            if self.ready is not None:
                admitted = self.ready.result() if self.ready.done() else end
                tool["wait_ms"] = round(1000 * (admitted - start))
                start = admitted
            if self.ready is None or self.ready.done():
                tool["run_ms"] = round(1000 * (end - start))


class ReplyTool(Protocol):
    definition: dict[str, Any]
    file_access: bool

    @property
    def unavailable_reason(self) -> str | None: ...

    def budget_status(self) -> dict[str, int | str]: ...

    def prepare(self, arguments: str, *, tool: dict, users: Callable) -> PreparedCall: ...

    def finish(self, result: Any) -> Completed: ...
