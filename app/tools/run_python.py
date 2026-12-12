import asyncio
import json

from app import prompts
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ToolError
from app.upstreams.runner.client import MAX_CODE_BYTES, PythonRunnerClient, RunnerError, valid_code


class RunPython:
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

    def __init__(self, runner: PythonRunnerClient):
        self.runner = runner
        self.attempts = 0
        self._serial = asyncio.Lock()

    @property
    def available(self) -> bool:
        return self.attempts < 2 and self.runner.available

    def instructions(self, offered: bool) -> str:
        return prompts.DEFAULT_RUN_PYTHON_INSTRUCTIONS if offered else ""

    def prepare(self, arguments: str) -> PreparedCall:
        error = "Provide one Python code string of up to 4096 UTF-8 bytes."
        if not self.available:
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
                    return await self.runner.run(deadline, code=code)
            except TimeoutError:
                raise ToolError("Python did not complete before the reply deadline.") from None
            except RunnerError as exc:
                raise ToolError(str(exc)) from exc

        return PreparedCall(run, retain_in_model_history=True)

    def finish(self, result: str) -> Completed:
        return Completed({"stdout": result})
