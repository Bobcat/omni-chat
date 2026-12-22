import asyncio
from collections.abc import Iterable

from app.config import LIMITS
from app.tools.bash import Bash
from app.tools.contract import ReplyTool
from app.tools.run_python import ExecutionBudget, RunPython
from app.tools.web_search import SearchTurn, WebSearch
from app.upstreams.sandbox.client import SandboxPool


SEARCH_MAX_CALLS = LIMITS.search_calls_per_reply
SEARCH_TIMEOUT_S = LIMITS.search_timeout_s


def select_reply_tools(
    search: WebSearch | None, *, spoken: bool = False, follow_up: bool = False,
    other_tools: Iterable[ReplyTool] = (),
) -> list[ReplyTool]:
    handlers: list[ReplyTool] = []
    if search is not None:
        handlers.append(SearchTurn(
            search, spoken=spoken, follow_up=follow_up,
            budget=SEARCH_MAX_CALLS, timeout=SEARCH_TIMEOUT_S,
        ))
    handlers.extend(other_tools)
    return handlers


def select_text_tools(
    runner: SandboxPool | None, *, owner: str, allow_bash: bool = False, allow_python: bool = True,
) -> list[ReplyTool]:
    handlers: list[ReplyTool] = []
    if runner is not None:
        # Submit this reply's execution calls in order to the shared pool.
        serial = asyncio.Lock()
        budget = ExecutionBudget()
        if allow_python:
            handlers.append(RunPython(runner, owner=owner, serial=serial, budget=budget))
        if allow_bash:
            handlers.append(Bash(runner, owner=owner, serial=serial, budget=budget))
    return handlers
