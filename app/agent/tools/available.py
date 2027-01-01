"""Choose the reply tools for the current chat and its file permissions."""

from app.agent.tools.bash import Bash
from app.agent.tools.contract import ReplyTool
from app.agent.tools.history import History
from app.agent.tools.view_image import ViewImage
from app.agent.tools.web_fetch import FetchTurn
from app.agent.tools.web_search import SearchTurn, Sources, WebSearch
from app.chats.files import ChatFiles, TemporaryFiles
from app.upstreams.sandbox.client import SandboxPool
from app.upstreams.web_fetch.client import FetchClient


def select_reply_tools(
    search: WebSearch | None, *, owner: str, runner: SandboxPool | None = None,
    files: ChatFiles | TemporaryFiles | None = None, public: bool = False,
    first_source: int = 1, fetch: FetchClient | None = None,
    view_image: bool = False, history: History | None = None,
) -> list[ReplyTool]:
    handlers: list[ReplyTool] = []
    sources = Sources(first_source)
    if search is not None:
        handlers.append(SearchTurn(search, sources, images=fetch is not None))
    if fetch is not None and files is not None:
        handlers.append(FetchTurn(fetch, sources, owner, files, search is not None))
    if runner is not None:
        handlers.append(Bash(runner, owner=owner, files=files, public=public))
        if view_image and files is not None and runner.available:
            handlers.append(ViewImage(runner, owner, files, public=public))
    if history is not None and history.turns:
        handlers.extend(history.tools())
    return handlers
