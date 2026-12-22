import asyncio

from app.tools.bash import Bash
from app.tools.contract import ReplyTool
from app.tools.run_python import ExecutionBudget, RunPython
from app.tools.web_search import SearchTurn, WebSearch
from app.upstreams.sandbox.client import SandboxPool


def select_reply_tools(
    search: WebSearch | None, *, owner: str, runner: SandboxPool | None = None,
    allow_python: bool = True, allow_bash: bool = False, first_source: int = 1,
) -> list[ReplyTool]:
    handlers: list[ReplyTool] = []
    if search is not None:
        handlers.append(SearchTurn(search, first_source))
    if runner is not None:
        # Submit this reply's execution calls in order to the shared pool.
        serial = asyncio.Lock()
        budget = ExecutionBudget()
        if allow_python:
            handlers.append(RunPython(runner, owner=owner, serial=serial, budget=budget))
        if allow_bash:
            handlers.append(Bash(runner, owner=owner, serial=serial, budget=budget))
    return handlers
