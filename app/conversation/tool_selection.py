import asyncio
from collections.abc import Callable, Iterable
from functools import partial
from uuid import UUID

from app.config import LIMITS
from app.attachments.memory import SessionFiles
from app.attachments.service import Attachments
from app.tools.bash import Bash
from app.tools.contract import Deferred, ReplyTool
from app.tools.create_csv import CreateCSV
from app.tools.run_python import ExecutionBudget, RunPython
from app.tools.transcribe_audio import TranscribeAudio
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
    runner: SandboxPool | None, attachments: Attachments | SessionFiles | None, *,
    owner: str, chat_id: str, allow_csv_output: bool, csv_file: UUID | None,
    audio_id: str | None, accept_transcription: Callable[[], Deferred] | None,
    voice_connected: Callable[[], bool], allow_bash: bool = False, allow_python: bool = True,
) -> tuple[list[ReplyTool], CreateCSV | None]:
    handlers: list[ReplyTool] = []
    creator = None
    if runner is not None:
        # Submit this reply's execution calls in order to the shared pool.
        serial = asyncio.Lock()
        budget = ExecutionBudget()
        open_csv = None
        if csv_file is not None:
            assert attachments is not None
            open_csv = partial(attachments.open, owner, chat_id, csv_file)
        if allow_python:
            handlers.append(RunPython(runner, owner=owner, open_csv=open_csv, serial=serial, budget=budget))
        if allow_bash:
            handlers.append(Bash(runner, owner=owner, open_csv=open_csv, serial=serial, budget=budget))
        if allow_csv_output:
            assert attachments is not None
            creator = CreateCSV(attachments, runner, owner, chat_id, voice_connected=voice_connected, serial=serial)
            handlers.append(creator)
    if accept_transcription is not None:
        handlers.append(TranscribeAudio(audio_id, accept_transcription))
    return handlers, creator
