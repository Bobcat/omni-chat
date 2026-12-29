import asyncio
from dataclasses import dataclass, replace
import json
from time import monotonic, time

from app import prompts
from app.config import LIMITS
from app.files import ChatFiles, TemporaryFiles, UploadLimit
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ReplyTool, ToolError
from app.upstreams.sandbox.client import MAX_CODE_BYTES, ProgramResult, SandboxError, SandboxPool, encode_program


# Allow for inaccurate byte estimates without encouraging longer programs.
ADVERTISED_CODE_BYTES = min(MAX_CODE_BYTES, 4096)


@dataclass
class ExecutionBudget:
    remaining: int = LIMITS.code_calls_per_reply


class RunPython(ReplyTool):
    _name = "Python"
    _profile = "python"
    _code_field = "code"
    _argument_error = f"Provide one Python code string of up to {ADVERTISED_CODE_BYTES} UTF-8 bytes."

    definition = {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": prompts.DEFAULT_RUN_PYTHON_DESCRIPTION.format(max_bytes=ADVERTISED_CODE_BYTES),
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string", "maxLength": ADVERTISED_CODE_BYTES}},
                "required": ["code"],
                "additionalProperties": False,
            },
        },
    }

    def __init__(
        self, runner: SandboxPool, *, owner: str,
        serial: asyncio.Lock | None = None, budget: ExecutionBudget | None = None,
        files: ChatFiles | TemporaryFiles | None = None, public: bool = False,
    ):
        self.runner = runner
        self.owner = owner
        self.public = public
        self.files = files
        self.file_access = files is not None
        self._budget = budget if budget is not None else ExecutionBudget()
        self._serial = files.lock if files is not None else serial or asyncio.Lock()

    @property
    def unavailable_reason(self) -> str | None:
        if not self._budget.remaining:
            return "The shared Python and Bash budget is exhausted for this reply."
        return None if self.runner.available else f"{self._name} is temporarily unavailable."

    def budget_status(self) -> dict[str, int | str]:
        if self._budget.remaining:
            return {"code_calls_remaining": self._budget.remaining}
        return {"code_calls_remaining": 0, "code_status": prompts.CODE_EXHAUSTED}

    def prepare(self, arguments: str) -> PreparedCall:
        if reason := self.unavailable_reason:
            raise ToolError(reason)
        self._budget.remaining -= 1
        if len(arguments) > 6 * MAX_CODE_BYTES + LIMITS.tool_argument_overhead_chars:
            raise MalformedToolArguments(self._argument_error)
        try:
            # Keep object pairs to reject duplicate fields.
            fields = json.loads(arguments, object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            raise MalformedToolArguments(self._argument_error) from None
        if not isinstance(fields, tuple) or len(fields) != 1 or fields[0][0] != self._code_field:
            raise MalformedToolArguments(self._argument_error)
        code = fields[0][1]
        source = encode_program(code)
        if source is None:
            raise MalformedToolArguments(self._argument_error)
        if len(source) > MAX_CODE_BYTES:
            raise ToolError(f"{self._name} code is {len(source)} UTF-8 bytes. Limit it to {ADVERTISED_CODE_BYTES} bytes per call.")
        ready = asyncio.get_running_loop().create_future()

        def admitted() -> None:
            if self.files:
                self.files.require_owner()
            ready.set_result(monotonic())

        async def run() -> ProgramResult:
            try:
                # Bound the lock wait separately so earlier calls cannot consume this call's pool time.
                async with asyncio.timeout(LIMITS.code_timeout_s) as timer, self._serial:
                    deadline = asyncio.get_running_loop().time() + LIMITS.code_timeout_s
                    timer.reschedule(deadline)
                    snapshot = await self.files.load() if self.files else ()
                    result = await self.runner.run(
                        deadline, code=code, profile=self._profile, fairness_key=self.owner, on_admitted=admitted,
                        files=snapshot, public=self.public, chat_json=prepared.chat_json,
                    )
                    if (self.files and result.output is not None and result.exit_code is not None
                            and not result.stop_reason and not result.files_error):
                        try:
                            before = {e.path: e.data for e in snapshot if e.path.startswith("output/")}
                            after = {e.path: e.data for e in result.output}
                            changes = {path: "removed" if after.get(path) is None else "updated"
                                       for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
                            prepared.publication = "unknown"
                            await self.files.save(snapshot, result.output)
                            prepared.publication = "changed" if changes or before.keys() != after.keys() else "unchanged"
                            if changes:
                                prepared.file_changes = {"at": time(), "paths": changes}
                        except UploadLimit:
                            prepared.publication = "discarded"
                            return replace(result, output=None, files_error="quota")
                        except ValueError:
                            prepared.publication = "discarded"
                            return replace(result, output=None, files_error="invalid_tree")
                        except OSError:
                            return replace(result, output=None, files_error="unknown")
                    return replace(result, output=None)
            except TimeoutError:
                status = "discarded: deadline" if self.files and ready.done() else None
                if prepared.publication == "unknown":
                    status = "unknown"
                raise ToolError(f"{self._name} timed out.", files=status) from None
            except SandboxError as exc:
                status = f"discarded: {exc.reason or 'failed'}" if self.files and ready.done() else None
                raise ToolError(str(exc), files=status) from exc
            except (OSError, ValueError):
                raise ToolError("Cannot read the files for this chat.") from None

        prepared = PreparedCall(run, ready=ready)
        return prepared

    def finish(self, result: ProgramResult) -> Completed:
        reason = result.files_error or result.stop_reason
        files = None
        if self.files and reason:
            files = "unknown" if reason == "unknown" else f"discarded: {reason}"
        if result.stop_reason == "deadline":
            raise ToolError(f"{self._name} timed out.", files=files)
        if result.stop_reason == "cancelled":
            raise ToolError(f"{self._name} was cancelled.", cancelled=True, files=files)
        if self._profile == "python" and result.exit_code not in (0, None):
            prefix = "SANDBOX_PYTHON_ERROR "
            diagnostic = next((line[len(prefix):] for line in reversed(result.stderr.splitlines())
                               if line.startswith(prefix) and 0 < len(line[len(prefix):].encode("utf-8")) <= LIMITS.code_diagnostic_bytes
                               and line.isprintable()), None)
            raise ToolError("Python did not complete successfully.", diagnostic=diagnostic, files=files)

        payload = {"stdout": result.stdout}
        if files is not None:
            payload["files"] = files
        if self._profile == "bash":
            payload.update(stderr=result.stderr, exit_code=result.exit_code)
        elif result.stderr:
            payload["stderr"] = result.stderr
        if result.stdout_truncated or result.stderr_truncated or result.stop_reason == "output_limit":
            payload.update(truncated=True, stopped=result.stop_reason == "output_limit",
                           stdout_truncated=result.stdout_truncated, stderr_truncated=result.stderr_truncated)
        if result.stop_reason == "output_limit":
            return Completed(payload, outcome="failed")
        if self._profile == "bash" and result.exit_code:
            return Completed(payload, outcome=f"exit {result.exit_code}")
        return Completed(payload)
