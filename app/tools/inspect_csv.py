import json
from uuid import UUID

from app import prompts
from app.attachments import AttachmentError
from app.attachments.inspection import InvalidCSV, inspect_csv
from app.attachments.service import Attachments
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ToolError
from app.upstreams.runner.client import PythonRunnerClient, RunnerError


class InspectCSV:
    definition = {
        "type": "function",
        "function": {
            "name": "inspect_csv",
            "description": prompts.DEFAULT_INSPECT_CSV_DESCRIPTION,
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }

    def __init__(self, attachments: Attachments, runner: PythonRunnerClient, owner: str, chat_id: str, file_id: UUID):
        self.attachments = attachments
        self.runner = runner
        self.owner = owner
        self.chat_id = chat_id
        self.file_id = file_id
        self.used = False

    @property
    def available(self) -> bool:
        return not self.used

    def instructions(self, offered: bool) -> str:
        return prompts.DEFAULT_INSPECT_CSV_INSTRUCTIONS if offered else ""

    def prepare(self, arguments: str) -> PreparedCall:
        try:
            empty = json.loads(arguments) == {}
        except (ValueError, RecursionError):
            empty = False
        if not empty:
            raise MalformedToolArguments("inspect_csv takes no arguments.")
        if self.used:
            raise ToolError("The CSV was already inspected for this reply.")
        self.used = True

        async def run(deadline: float):
            opened = self.attachments.open(self.owner, self.chat_id, self.file_id)
            if opened is None:
                raise ToolError("The selected CSV is unavailable.")
            record, source = opened
            with source:
                if record["format"] != "csv":
                    raise ToolError("The selected file is not a CSV.")
                try:
                    return await inspect_csv(self.runner, source, record["size_bytes"], deadline)
                except (InvalidCSV, AttachmentError, RunnerError) as exc:
                    raise ToolError(str(exc)) from exc

        return PreparedCall(run)

    def finish(self, result: dict) -> Completed:
        return Completed(result)
