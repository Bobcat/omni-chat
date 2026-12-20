import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import json
from typing import BinaryIO

from app import prompts
from app.config import LIMITS
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ReplyTool, ToolError
from app.upstreams.sandbox.client import MAX_CODE_BYTES, ProgramResult, SandboxError, SandboxPool, valid_code


@dataclass
class ExecutionBudget:
    remaining: int = LIMITS.code_calls_per_reply


class RunPython(ReplyTool):
    _name = "Python"
    _profile = "python"
    _code_field = "code"
    _argument_error = f"Provide one Python code string of up to {MAX_CODE_BYTES} UTF-8 bytes."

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
        self, runner: SandboxPool, *, owner: str, open_csv: Callable[[], tuple[dict, BinaryIO] | None] | None = None,
        serial: asyncio.Lock | None = None, budget: ExecutionBudget | None = None,
    ):
        self.runner = runner
        self.owner = owner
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
        if len(arguments) > 6 * MAX_CODE_BYTES + LIMITS.tool_argument_overhead_chars:
            raise MalformedToolArguments(self._argument_error)
        try:
            # Keep object pairs to reject duplicate fields.
            fields = json.loads(arguments, object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            raise MalformedToolArguments(self._argument_error) from None
        if (not isinstance(fields, tuple) or len(fields) != 1 or fields[0][0] != self._code_field
                or not isinstance(code := fields[0][1], str) or not valid_code(code)):
            raise MalformedToolArguments(self._argument_error)
        ready = asyncio.Event()

        async def run(deadline: float) -> ProgramResult:
            try:
                options = {"code": code, "profile": self._profile, "fairness_key": self.owner,
                           "on_admitted": ready.set}
                async with asyncio.timeout_at(deadline), self._serial:
                    if self.open_csv is None:
                        return await self.runner.run(deadline, **options)
                    opened = self.open_csv()
                    if opened is None:
                        raise ToolError("The selected CSV is unavailable.")
                    record, source = opened
                    with source:
                        if record["format"] != "csv":
                            raise ToolError("The selected file is not a CSV.")
                        return await self.runner.run(deadline, csv_input=(source, record["size_bytes"]), **options)
            except TimeoutError:
                raise ToolError(f"{self._name} did not complete before the reply deadline.") from None
            except SandboxError as exc:
                raise ToolError(str(exc)) from exc

        return PreparedCall(run, retain_in_model_history=self.open_csv is None, ready=ready)

    def finish(self, result: ProgramResult) -> Completed:
        if result.stop_reason == "deadline":
            raise ToolError(f"{self._name} timed out.")
        if result.stop_reason == "cancelled":
            raise ToolError(f"{self._name} was cancelled.")
        if self._profile == "python" and result.exit_code not in (0, None):
            prefix = "SANDBOX_PYTHON_ERROR "
            diagnostic = next((line[len(prefix):] for line in reversed(result.stderr.splitlines())
                               if line.startswith(prefix) and 0 < len(line[len(prefix):].encode("utf-8")) <= LIMITS.code_diagnostic_bytes
                               and line.isprintable()), None)
            raise ToolError("Python did not complete successfully.", diagnostic=diagnostic)

        payload = {"stdout": result.stdout}
        activity = {}
        if self._profile == "bash":
            payload.update(stderr=result.stderr, exit_code=result.exit_code)
        elif result.stderr:
            payload["stderr"] = result.stderr
        if result.stdout_truncated or result.stderr_truncated or result.stop_reason == "output_limit":
            activity = {"truncated": True, "stopped": result.stop_reason == "output_limit"}
            payload.update(activity, stdout_truncated=result.stdout_truncated, stderr_truncated=result.stderr_truncated)
        return Completed(payload, activity)
