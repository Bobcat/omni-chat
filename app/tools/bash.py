from app.prompts import DEFAULT_BASH_DESCRIPTION
from app.tools.run_python import ADVERTISED_CODE_BYTES, RunPython


class Bash(RunPython):
    _name = "Bash"
    _profile = "bash"
    _code_field = "command"
    _argument_error = f"Provide one Bash command of up to {ADVERTISED_CODE_BYTES} UTF-8 bytes."

    definition = {
        "type": "function",
        "function": {
            "name": "bash",
            "description": DEFAULT_BASH_DESCRIPTION.format(max_bytes=ADVERTISED_CODE_BYTES),
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "maxLength": ADVERTISED_CODE_BYTES}},
                "required": ["command"],
                "additionalProperties": False,
            },
        },
    }
