from app.files import ChatFiles, TemporaryFiles
from app.tools.bash import Bash
from app.tools.contract import ReplyTool
from app.tools.web_search import SearchTurn, WebSearch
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
