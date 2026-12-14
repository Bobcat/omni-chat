import asyncio
from collections.abc import Callable
import json
from typing import BinaryIO

from app import prompts
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ReplyTool, ToolError
from app.upstreams.runner.client import MAX_CODE_BYTES, PythonRunnerClient, RunnerError, valid_code


class RunPython(ReplyTool):
    definition = {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": prompts.DEFAULT_RUN_PYTHON_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string", "maxLength": MAX_CODE_BYTES}},
                "required": ["code"],
                "additionalProperties": False,
            },
        },
    }

    def __init__(
        self, runner: PythonRunnerClient, *, open_csv: Callable[[], tuple[dict, BinaryIO] | None] | None = None,
        require_csv: bool = False, serial: asyncio.Lock | None = None,
    ):
        self.runner = runner
        self.open_csv = open_csv
        self.require_csv = require_csv
        self.attempts = 0
        self._serial = serial if serial is not None else asyncio.Lock()

    @property
    def available(self) -> bool:
        return (self.attempts < 2 and self.runner.available
                and (not self.require_csv or self.open_csv is not None))

    def prepare(self, arguments: str) -> PreparedCall:
        error = "Provide one Python code string of up to 4096 UTF-8 bytes."
        if not self.available:
            if self.require_csv and self.open_csv is None:
                raise ToolError("Python in this chat requires a selected CSV.")
            if self.attempts < 2:
                raise ToolError("Python is temporarily unavailable.")
            raise ToolError("Python is not available for another call in this reply.")
        self.attempts += 1
        if len(arguments) > 6 * MAX_CODE_BYTES + 1024:
            raise MalformedToolArguments(error)
        try:
            # Keep object pairs to reject duplicate fields.
            fields = json.loads(arguments, object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            raise MalformedToolArguments(error) from None
        if (not isinstance(fields, tuple) or len(fields) != 1 or fields[0][0] != "code"
                or not isinstance(code := fields[0][1], str) or not valid_code(code)):
            raise MalformedToolArguments(error)

        async def run(deadline: float) -> str:
            try:
                async with asyncio.timeout_at(deadline), self._serial:
                    if self.open_csv is None:
                        return await self.runner.run(deadline, code=code)
                    opened = self.open_csv()
                    if opened is None:
                        raise ToolError("The selected CSV is unavailable.")
                    record, source = opened
                    with source:
                        if record["format"] != "csv":
                            raise ToolError("The selected file is not a CSV.")
                        return await self.runner.run(deadline, code=code, csv_input=(source, record["size_bytes"]))
            except TimeoutError:
                raise ToolError("Python did not complete before the reply deadline.") from None
            except RunnerError as exc:
                raise ToolError(str(exc)) from exc

        return PreparedCall(run, retain_in_model_history=self.open_csv is None)

    def finish(self, result: str) -> Completed:
        return Completed({"stdout": result})
