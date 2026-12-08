"""Fixed guest command and result contract for MP3 inspection."""

import json
from math import isfinite


FFPROBE_SHA256 = "a1ff3a4a91a4eb0080659fbd2ae9b8c3aa9c0d3e0d701f302540d3710d380bc9"
MAX_DURATION_MS = 2 * 60 * 60 * 1000
GUEST = """\
import os

with open('/proc/gvisor/kernel_is_gvisor', 'rb'):
    pass
assert os.geteuid() == os.getegid() == 65534
print('ready', flush=True)
pid = os.fork()
if pid == 0:
    try:
        os.execv('/usr/bin/ffprobe', ['/usr/bin/ffprobe', '-v', 'quiet',
                 '-protocol_whitelist', 'file', '-f', 'mp3', '-show_entries',
                 'format=format_name,duration', '-of', 'json', '/input.mp3'])
    except OSError:
        os._exit(127)
_, status = os.waitpid(pid, 0)
print('status', os.waitstatus_to_exitcode(status), flush=True)
"""


def outcome(output: bytes) -> dict[str, str | int] | None:
    if not output.startswith(b"ready\n"):
        return None
    body, separator, status = output.rpartition(b"\nstatus ")
    body = body.removeprefix(b"ready").strip()
    if not separator:
        return None
    if status not in {b"0\n", b"1\n"}:
        return None
    try:
        result = json.loads(body) if body else {}
    except (ValueError, RecursionError):
        return None
    if status == b"1\n":
        return {"status": "invalid_mp3"} if result == {} else None
    try:
        info = result["format"]
        if info["format_name"] != "mp3":
            return {"status": "invalid_mp3"}
        seconds = float(info["duration"])
    except (ValueError, KeyError, TypeError, OverflowError):
        return {"status": "invalid_mp3"}
    if not isfinite(seconds) or seconds <= 0:
        return {"status": "invalid_mp3"}
    if seconds > 7201 or not 0 < (duration := round(seconds * 1000)) <= MAX_DURATION_MS:
        return {"status": "too_long"}
    return {"status": "ok", "duration_ms": duration}
