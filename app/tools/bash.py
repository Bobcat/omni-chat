from app.prompts import DEFAULT_BASH_DESCRIPTION
from app.tools.run_python import RunPython
from app.upstreams.runner.client import MAX_CODE_BYTES


def shell_script(command: str) -> str:
    # This script runs inside the pinned, offline runner image.
    return (
        "import subprocess\n"
        "result = subprocess.run(\n"
        f'    ["/usr/bin/bash", "--noprofile", "--norc", "-c", {command!r}],\n'
        '    env={"PATH": "/usr/bin", "LC_ALL": "C"},\n'
        "    stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT,\n"
        ")\n"
        'print(f"\\n[Bash exit {result.returncode}]", flush=True)\n'
    )


class Bash(RunPython):
    _name = "Bash"
    _code_field = "command"
    _argument_error = "Provide one Bash command that fits in the runner's 4096-byte script limit."
    _runner_code = staticmethod(shell_script)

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
