import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import json
from typing import BinaryIO

from app import prompts
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ReplyTool, ToolError
from app.upstreams.runner.client import MAX_CODE_BYTES, PythonPreview, PythonRunnerClient, RunnerError, valid_code


@dataclass
class ExecutionBudget:
    remaining: int = 8


class RunPython(ReplyTool):
    _name = "Python"
    _code_field = "code"
    _argument_error = "Provide one Python code string of up to 4096 UTF-8 bytes."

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
        serial: asyncio.Lock | None = None, budget: ExecutionBudget | None = None,
    ):
        self.runner = runner
        self.open_csv = open_csv
        self._budget = budget if budget is not None else ExecutionBudget()
        self._serial = serial if serial is not None else asyncio.Lock()

    @property
    def available(self) -> bool:
        return self._budget.remaining > 0 and self.runner.available

    def prepare(self, arguments: str) -> PreparedCall:
        if not self.available:
            if self._budget.remaining:
                raise ToolError(f"{self._name} is temporarily unavailable.")
            raise ToolError(f"{self._name} is not available for another call in this reply.")
        self._budget.remaining -= 1
        if len(arguments) > 6 * MAX_CODE_BYTES + 1024:
            raise MalformedToolArguments(self._argument_error)
        try:
            # Keep object pairs to reject duplicate fields.
            fields = json.loads(arguments, object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            raise MalformedToolArguments(self._argument_error) from None
        if (not isinstance(fields, tuple) or len(fields) != 1 or fields[0][0] != self._code_field
                or not isinstance(code := fields[0][1], str) or not valid_code(code)):
            raise MalformedToolArguments(self._argument_error)
        code = self._runner_code(code)
        if not valid_code(code):
            raise ToolError("The wrapped runner script is too long. Shorten the tool input and try again.")

        async def run(deadline: float) -> str | PythonPreview:
            try:
                async with asyncio.timeout_at(deadline), self._serial:
                    if self.open_csv is None:
                        return await self.runner.run(deadline, code=code, name=self._name)
                    opened = self.open_csv()
                    if opened is None:
                        raise ToolError("The selected CSV is unavailable.")
                    record, source = opened
                    with source:
                        if record["format"] != "csv":
                            raise ToolError("The selected file is not a CSV.")
                        return await self.runner.run(deadline, code=code, name=self._name,
                                                     csv_input=(source, record["size_bytes"]))
            except TimeoutError:
                raise ToolError(f"{self._name} did not complete before the reply deadline.") from None
            except RunnerError as exc:
                raise ToolError(str(exc), diagnostic=exc.diagnostic) from exc

        return PreparedCall(run, retain_in_model_history=self.open_csv is None)

    def _runner_code(self, code: str) -> str:
        return code

    def finish(self, result: str | PythonPreview) -> Completed:
        if isinstance(result, PythonPreview):
            return Completed(
                {"stdout": result.stdout, "truncated": True, "stopped": result.stopped},
                {"truncated": True, "stopped": result.stopped},
            )
        return Completed({"stdout": result})
