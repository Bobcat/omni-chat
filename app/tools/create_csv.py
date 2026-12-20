import asyncio
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from io import BytesIO
import json
import re
import unicodedata

from app import prompts
from app.config import LIMITS
from app.attachments import AttachmentError
from app.attachments.inspection import InvalidCSV, inspect_csv
from app.attachments.memory import SessionFiles
from app.attachments.service import Attachments
from app.tools.contract import Completed, PreparedCall, ReplyTool, ToolError
from app.upstreams.sandbox.client import (
    MAX_CODE_BYTES, SandboxError, SandboxPool, valid_code, valid_runner_text,
)


MAX_OUTPUT_BYTES = LIMITS.csv_output_bytes
_MAX_ROWS = LIMITS.csv_output_rows
_MAX_COLUMNS = LIMITS.csv_output_columns
_FILENAME = re.compile(rf"[A-Za-z0-9_-]{{1,{LIMITS.csv_output_name_chars}}}\.csv")
_SIGNED_NUMBER = re.compile(r"[+-][0-9]+(?:[.,][0-9]+)?")


@dataclass(frozen=True)
class CSVOutput:
    name: str
    data: bytes


class CreateCSV(ReplyTool):
    definition = {
        "type": "function",
        "function": {
            "name": "create_csv",
            "description": prompts.DEFAULT_CREATE_CSV_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string"},
                    "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                },
                "required": ["filename", "rows"],
                "additionalProperties": False,
            },
        },
    }

    def __init__(
        self, attachments: Attachments | SessionFiles, runner: SandboxPool, owner: str, chat_id: str,
        *, voice_connected: Callable[[], bool] | None = None, serial: asyncio.Lock | None = None,
    ):
        self.attachments = attachments
        self.runner = runner
        self.owner = owner
        self.chat_id = chat_id
        self.voice_connected = voice_connected
        self._serial = serial if serial is not None else asyncio.Lock()
        self._preparations_left = LIMITS.csv_create_attempts
        self.output: CSVOutput | None = None
        self._reservation = ExitStack()

    @property
    def available(self) -> bool:
        return (self._preparations_left > 0 and self.runner.available
                and (self.voice_connected is None or not self.voice_connected()))

    def close(self) -> None:
        self.output = None
        self._reservation.close()

    def prepare(self, arguments: str) -> PreparedCall:
        if not self.available:
            if self._preparations_left <= 0:
                raise ToolError("CSV creation is not available for another call in this reply.")
            if self.voice_connected is not None and self.voice_connected():
                raise ToolError("Close the voice session before creating a CSV file.")
            raise ToolError("CSV creation is temporarily unavailable.")
        self._preparations_left -= 1
        name, rows = self._arguments(arguments)
        # ascii() writes only Python literals for the validated lists and strings.
        code = f"import _csv\nimport sys\n_csv.writer(sys.stdout).writerows({ascii(rows)})\n"
        if not valid_code(code):
            raise ToolError("The CSV data is too large for this tool.")
        self._preparations_left = 0
        ready = asyncio.Event()

        async def run(deadline: float) -> CSVOutput:
            try:
                async with asyncio.timeout_at(deadline), self._serial:
                    if self.voice_connected is not None and self.voice_connected():
                        raise ToolError("Close the voice session before creating a CSV file.")
                    with ExitStack() as reservation:
                        reservation.enter_context(self.attachments.reserve_csv(self.owner, self.chat_id, output=True))
                        result = await self.runner.run(deadline, code=code, fairness_key=self.owner,
                                                       on_admitted=ready.set)
                        if result.stdout_truncated or result.stop_reason == "output_limit":
                            raise ToolError("The generated CSV exceeds the output bounds.")
                        if result.exit_code != 0:
                            raise ToolError("The CSV could not be generated.")
                        data = result.stdout.encode("utf-8")
                        if not 0 < len(data) <= MAX_OUTPUT_BYTES:
                            raise ToolError("The generated CSV exceeds the output bounds.")
                        with BytesIO(data) as source:
                            counts = await inspect_csv(self.runner, source, len(data), owner=self.owner, deadline=deadline)
                        if counts != {"records": len(rows), "columns": len(rows[0])}:
                            raise ToolError("The generated CSV has unexpected dimensions.")
                        self._reservation = reservation.pop_all()
                        return CSVOutput(name, data)
            except TimeoutError:
                raise ToolError("CSV creation did not complete before the reply deadline.") from None
            except InvalidCSV as exc:
                raise ToolError("The generated CSV could not be verified.") from exc
            except (AttachmentError, SandboxError) as exc:
                raise ToolError(str(exc)) from exc

        return PreparedCall(run, ready=ready)

    def finish(self, result: CSVOutput) -> Completed:
        self.output = result
        return Completed({"filename": result.name, "state": "ready_to_attach"})

    @staticmethod
    def _arguments(arguments: str) -> tuple[str, list[list[str]]]:
        error = "Provide a .csv filename and nonempty rows of text cells with equal column counts."
        if len(arguments) > 6 * MAX_CODE_BYTES + LIMITS.tool_argument_overhead_chars:
            raise ToolError("The CSV data is too large for this tool.")
        try:
            fields = json.loads(arguments, object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            raise ToolError(error) from None
        if not isinstance(fields, tuple) or len(fields) != 2 or {key for key, _ in fields} != {"filename", "rows"}:
            raise ToolError(error)
        values = dict(fields)
        name, rows = values["filename"], values["rows"]
        if not isinstance(name, str) or not _FILENAME.fullmatch(name):
            raise ToolError("Use a .csv filename with letters, digits, hyphens or underscores.")
        if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_ROWS or not isinstance(rows[0], list):
            raise ToolError(error)
        columns = len(rows[0])
        if not 1 <= columns <= _MAX_COLUMNS:
            raise ToolError(error)
        for row_number, row in enumerate(rows, start=1):
            if not isinstance(row, list) or len(row) != columns or not all(isinstance(cell, str) for cell in row):
                raise ToolError(error)
            for column_number, cell in enumerate(row, start=1):
                if not valid_runner_text(cell):
                    raise ToolError(
                        f"CSV cell at row {row_number}, column {column_number} must use printable characters, "
                        "regular spaces, tabs or line breaks."
                    )
                value = unicodedata.normalize("NFKC", cell).lstrip()
                if value.startswith(("=", "+", "-", "@")) and not _SIGNED_NUMBER.fullmatch(value):
                    raise ToolError(
                        f"CSV cell at row {row_number}, column {column_number} must contain a plain value "
                        "without spreadsheet formulas."
                    )
        return name, rows
