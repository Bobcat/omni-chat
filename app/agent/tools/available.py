"""Choose the reply tools for the current chat and its file permissions."""

from app.agent.tools.bash import Bash
from app.agent.tools.contract import ReplyTool
from app.agent.tools.web_search import SearchTurn, WebSearch
from app.chats.files import ChatFiles, TemporaryFiles
from app.upstreams.sandbox.client import SandboxPool


def select_reply_tools(
    search: WebSearch | None, *, owner: str, runner: SandboxPool | None = None,
    files: ChatFiles | TemporaryFiles | None = None, public: bool = False,
    first_source: int = 1,
) -> list[ReplyTool]:
    handlers: list[ReplyTool] = []
    if search is not None:
        handlers.append(SearchTurn(search, first_source))
    if runner is not None:
        handlers.append(Bash(runner, owner=owner, files=files, public=public))
    return handlers
