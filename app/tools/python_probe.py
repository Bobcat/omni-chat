import json

from app import prompts
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ToolError
from app.upstreams.python_probe import PythonProbeRunner


class PythonProbe:
    definition = {
        "type": "function",
        "function": {
            "name": "python_probe",
            "description": prompts.DEFAULT_PYTHON_PROBE_DESCRIPTION,
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }

    def __init__(self, runner: PythonProbeRunner):
        self.runner = runner
        self.prepared = False

    @property
    def available(self) -> bool:
        return not self.prepared and self.runner.available

    def instructions(self, offered: bool) -> str:
        return prompts.DEFAULT_PYTHON_PROBE_INSTRUCTIONS if offered else ""

    def prepare(self, arguments: str) -> PreparedCall:
        try:
            args = json.loads(arguments)
        except (ValueError, RecursionError):
            raise MalformedToolArguments("The fixed Python probe accepts no arguments.") from None
        if args != {}:
            raise MalformedToolArguments("The fixed Python probe accepts no arguments.")
        if not self.available:
            raise ToolError("The fixed Python probe is not available.")
        self.prepared = True
        return PreparedCall(self.runner.run)

    def finish(self, result: str) -> Completed:
        return Completed({"stdout": result})
