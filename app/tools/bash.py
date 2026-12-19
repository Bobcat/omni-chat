from app.prompts import DEFAULT_BASH_DESCRIPTION
from app.tools.run_python import RunPython
from app.upstreams.sandbox_pool.client import MAX_CODE_BYTES


class Bash(RunPython):
    _name = "Bash"
    _profile = "bash"
    _code_field = "command"
    _argument_error = "Provide one Bash command of up to 4096 UTF-8 bytes."

    definition = {
        "type": "function",
        "function": {
            "name": "bash",
            "description": DEFAULT_BASH_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "maxLength": MAX_CODE_BYTES}},
                "required": ["command"],
                "additionalProperties": False,
            },
        },
    }
