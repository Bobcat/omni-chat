"""Read receipts published by the separate fixed-workload launcher."""

import os
from pathlib import Path
import pwd
import socket
import stat
import sys

from . import ipc, recovery


RUNTIME = Path("/run/omnichat-probe-status")


def handle_status(connection: socket.socket, settled_dir: Path, app_uid: int,
                  *, owner_uid: int | None = None) -> None:
    try:
        run_id = ipc.read_status_request(connection, app_uid=app_uid)
    except (PermissionError, ValueError, TimeoutError, ConnectionError, RecursionError):
        return
    settled = recovery.is_settled(settled_dir, run_id, owner_uid=owner_uid)
    try:
        ipc.send_status(connection, run_id, settled=settled)
    except (ConnectionError, TimeoutError):
        pass


def main() -> None:
    if not sys.flags.isolated or sys.argv[1:]:
        raise SystemExit("Start the read-only status service with python3 -I and no arguments")
    account = pwd.getpwnam("omnichat-status")
    owner_uid = pwd.getpwnam("omnichat-runner").pw_uid
    app_uid = int(os.environ["OMNICHAT_RUNNER_APP_UID"])
    pwd.getpwuid(app_uid)
    if (os.geteuid() != account.pw_uid or os.getegid() != account.pw_gid
            or not set(os.getgroups()) <= {account.pw_gid}
            or len({0, account.pw_uid, owner_uid, app_uid}) != 4
            or os.environ.get("RUNTIME_DIRECTORY") != str(RUNTIME)
            or "NoNewPrivs:\t1" not in Path("/proc/self/status").read_text().splitlines()):
        raise SystemExit("Status service requires a separate account and its restricted systemd unit")

    receipts = RUNTIME / "receipts"
    info = receipts.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid
            or stat.S_IMODE(info.st_mode) != 0o710
            or not os.statvfs(receipts).f_flag & os.ST_RDONLY or not os.access(receipts, os.X_OK)):
        raise SystemExit("Status service requires the read-only launcher receipt mount")
    os.umask(0o077)
    with ipc.listen(RUNTIME, app_uid) as listener:
        while True:
            connection, _ = listener.accept()
            with connection:
                handle_status(connection, receipts, app_uid, owner_uid=owner_uid)
