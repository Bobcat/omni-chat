import asyncio
from collections.abc import Callable, Iterable
from functools import partial
from uuid import UUID

from app.attachments.service import Attachments
from app.tools.contract import Deferred, ReplyTool
from app.tools.create_csv import CreateCSV
from app.tools.inspect_csv import InspectCSV
from app.tools.run_python import RunPython
from app.tools.transcribe_audio import TranscribeAudio
from app.tools.web_search import SearchTurn, WebSearch
from app.upstreams.runner.client import PythonRunnerClient


SEARCH_MAX_CALLS = 4
SEARCH_TIMEOUT_S = 8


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
    runner: PythonRunnerClient | None, attachments: Attachments | None, *,
    owner: str, chat_id: str, private: bool, allow_csv_output: bool, csv_file: UUID | None,
    python_csv: bool, audio_id: str | None, accept_transcription: Callable[[], Deferred],
    voice_connected: Callable[[], bool],
) -> tuple[list[ReplyTool], CreateCSV | None]:
    if audio_id is not None:
        return [TranscribeAudio(audio_id, accept_transcription)], None
    if csv_file is not None and not python_csv:
        assert attachments is not None and runner is not None
        return [InspectCSV(attachments, runner, owner, chat_id, csv_file)], None
    if runner is None:
        return [], None

    handlers: list[ReplyTool] = []
    # Python and CSV creation share one launcher slot per reply.
    serial = asyncio.Lock()
    if csv_file is not None:
        assert attachments is not None
        handlers.append(RunPython(runner, open_csv=partial(attachments.open, owner, chat_id, csv_file), serial=serial))
    elif not private:
        handlers.append(RunPython(runner, serial=serial))
    creator = None
    if allow_csv_output:
        assert attachments is not None
        creator = CreateCSV(attachments, runner, owner, chat_id, voice_connected=voice_connected, serial=serial)
        handlers.append(creator)
    return handlers, creator
