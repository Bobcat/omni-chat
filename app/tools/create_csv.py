from contextlib import ExitStack
from dataclasses import dataclass
from io import BytesIO
import json
import re
import unicodedata

from app import prompts
from app.attachments.inspection import InvalidCSV, inspect_csv
from app.attachments.service import Attachments
from app.tools.contract import Completed, PreparedCall, ToolError
from app.upstreams.runner.client import MAX_CODE_BYTES, PythonRunnerClient, valid_code


MAX_OUTPUT_BYTES = 4096
_MAX_ROWS = 128
_MAX_COLUMNS = 128
_FILENAME = re.compile(r"[A-Za-z0-9_-]{1,64}\.csv")
_SIGNED_NUMBER = re.compile(r"[+-][0-9]+(?:[.,][0-9]+)?")


@dataclass(frozen=True)
class CSVOutput:
    name: str
    data: bytes


class CreateCSV:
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

    def __init__(self, attachments: Attachments, runner: PythonRunnerClient, owner: str, chat_id: str):
        self.attachments = attachments
        self.runner = runner
        self.owner = owner
        self.chat_id = chat_id
        self.used = False
        self.output: CSVOutput | None = None
        self._reservation = ExitStack()

    @property
    def available(self) -> bool:
        return not self.used and self.runner.available

    def instructions(self, offered: bool) -> str:
        return prompts.DEFAULT_CREATE_CSV_INSTRUCTIONS if offered else ""

    def close(self) -> None:
        self.output = None
        self._reservation.close()

    def prepare(self, arguments: str) -> PreparedCall:
        if not self.available:
            raise ToolError("CSV creation is not available for another call in this reply.")
        self.used = True
        name, rows = self._arguments(arguments)
        # ascii() writes only Python literals for the validated lists and strings.
        code = f"import _csv\nimport sys\n_csv.writer(sys.stdout).writerows({ascii(rows)})\n"
        if not valid_code(code):
            raise ToolError("The CSV data is too large for this tool.")

        async def run(deadline: float) -> CSVOutput:
            with ExitStack() as reservation:
                reservation.enter_context(self.attachments.reserve_csv(self.owner, self.chat_id))
                result = await self.runner.run(deadline, code=code)
                data = result.encode("utf-8")
                if not 0 < len(data) <= MAX_OUTPUT_BYTES:
                    raise ToolError("The generated CSV exceeds the output bounds.")
                with BytesIO(data) as source:
                    try:
                        counts = await inspect_csv(self.runner, source, len(data), deadline)
                    except InvalidCSV as exc:
                        raise ToolError("The generated CSV could not be verified.") from exc
                if counts != {"records": len(rows), "columns": len(rows[0])}:
                    raise ToolError("The generated CSV has unexpected dimensions.")
                self._reservation = reservation.pop_all()
                return CSVOutput(name, data)

        return PreparedCall(run)

    def finish(self, result: CSVOutput) -> Completed:
        self.output = result
        return Completed({"filename": result.name, "state": "ready_to_attach"})

    @staticmethod
    def _arguments(arguments: str) -> tuple[str, list[list[str]]]:
        error = "Provide a .csv filename and nonempty rows of text cells with equal column counts."
        if len(arguments) > 6 * MAX_CODE_BYTES + 1024:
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
        for row in rows:
            if not isinstance(row, list) or len(row) != columns or not all(isinstance(cell, str) for cell in row):
                raise ToolError(error)
            for cell in row:
                value = unicodedata.normalize("NFKC", cell).lstrip()
                if value.startswith(("=", "+", "-", "@")) and not _SIGNED_NUMBER.fullmatch(value):
                    raise ToolError("CSV cells must contain plain values without spreadsheet formulas.")
        return name, rows
