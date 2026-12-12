"""Local socket protocol for runner job and status requests."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
import re
import socket
import stat
import struct
import subprocess
import time
from pathlib import Path


_HEADER = struct.Struct("!I")
_PEER_CREDENTIALS = struct.Struct("=iII")
_MAX_REQUEST_BYTES = 1024
_READ_SECONDS = 1.0
_MAX_ADMISSION_NS = 5_000_000_000
_MP3_ADMISSION_NS = 12_000_000_000
MAX_MP3_BYTES = 128 * 1024 * 1024
MAX_CODE_BYTES = 4096
MAX_PYTHON_OUTPUT_BYTES = 4096
_PYTHON_REQUEST_BYTES = 6 * MAX_CODE_BYTES + _MAX_REQUEST_BYTES
_REQUEST_FIELDS = {"op", "profile", "run_id", "admit_before_ns"}
_RUN_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class JobRequest:
    run_id: str
    admit_before_ns: int


@dataclass(frozen=True)
class Mp3Request(JobRequest):
    size: int


@dataclass(frozen=True)
class PythonRequest(JobRequest):
    code: bytes


@dataclass(frozen=True)
class CsvRequest(PythonRequest):
    size: int


class ExpiredJobRequest(ValueError):
    def __init__(self, run_id: str):
        super().__init__("fixture admission deadline expired")
        self.run_id = run_id


def _read_exact(connection: socket.socket, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("fixture request timed out")
        connection.settimeout(remaining)
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise ValueError("incomplete fixture request")
        data.extend(chunk)
    return bytes(data)


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate fixture request field")
        fields[key] = value
    return fields


def _read_request(connection: socket.socket, app_uid: int, max_bytes: int = _MAX_REQUEST_BYTES):
    if connection.family != socket.AF_UNIX or connection.type != socket.SOCK_STREAM:
        raise PermissionError("runner requires a Unix stream socket")
    _, uid, _ = _PEER_CREDENTIALS.unpack(
        connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER_CREDENTIALS.size)
    )
    if app_uid <= 0 or uid != app_uid:
        raise PermissionError("runner peer is not the app account")

    deadline = time.monotonic() + _READ_SECONDS
    previous_timeout = connection.gettimeout()
    try:
        size, = _HEADER.unpack(_read_exact(connection, _HEADER.size, deadline))
        if not 0 < size <= max_bytes:
            raise ValueError("invalid fixture request size")
        body = _read_exact(connection, size, deadline)
    finally:
        connection.settimeout(previous_timeout)

    return json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)


def valid_run_id(run_id) -> bool:
    return isinstance(run_id, str) and _RUN_ID.fullmatch(run_id) is not None


def _admission(request: dict, max_ns: int) -> tuple[str, int]:
    run_id = request["run_id"]
    if not valid_run_id(run_id):
        raise ValueError("invalid fixture run ID")
    admit_before = request["admit_before_ns"]
    now = time.monotonic_ns()
    if type(admit_before) is not int or not 0 < admit_before <= now + max_ns:
        raise ValueError("invalid fixture admission deadline")
    if admit_before <= now:
        raise ExpiredJobRequest(run_id)
    return run_id, admit_before


def read_fixture_request(connection: socket.socket, *, app_uid: int) -> JobRequest:
    """Check OS credentials and read exactly one length-prefixed request."""
    request = _read_request(connection, app_uid)
    if not isinstance(request, dict) or request.keys() != _REQUEST_FIELDS:
        raise ValueError("invalid fixture request fields")
    if request["op"] != "run" or request["profile"] != "python-fixture":
        raise ValueError("unsupported fixture request")
    return JobRequest(*_admission(request, _MAX_ADMISSION_NS))


def read_mp3_request(connection: socket.socket, *, app_uid: int) -> Mp3Request:
    request = _read_request(connection, app_uid)
    if (not isinstance(request, dict) or request.keys() != _REQUEST_FIELDS | {"size"}
            or request["op"] != "run" or request["profile"] != "mp3-inspection"
            or type(request["size"]) is not int or not 0 < request["size"] <= MAX_MP3_BYTES):
        raise ValueError("invalid MP3 inspection request")
    return Mp3Request(*_admission(request, _MP3_ADMISSION_NS), request["size"])


def read_python_request(connection: socket.socket, *, app_uid: int) -> PythonRequest:
    request = _read_request(connection, app_uid, _PYTHON_REQUEST_BYTES)
    if isinstance(request, dict) and request.get("profile") == "csv-inspection":
        from .profiles import csv as csv_profile

        if (request.keys() != _REQUEST_FIELDS | {"size"} or request["op"] != "run"
                or type(request["size"]) is not int or not 0 < request["size"] <= csv_profile.MAX_BYTES):
            raise ValueError("invalid CSV inspection request")
        return CsvRequest(*_admission(request, _MAX_ADMISSION_NS), csv_profile.PROGRAM, request["size"])
    if (not isinstance(request, dict) or request.keys() != _REQUEST_FIELDS | {"code"}
            or request["op"] != "run" or request["profile"] != "python-text"
            or not isinstance(code := request["code"], str) or not code.strip() or "\0" in code):
        raise ValueError("invalid Python request")
    data = code.encode("utf-8")
    if len(data) > MAX_CODE_BYTES:
        raise ValueError("Python code exceeds its byte limit")
    return PythonRequest(*_admission(request, _MAX_ADMISSION_NS), data)


def spool_file(connection: socket.socket, request: Mp3Request | CsvRequest, target: Path) -> None:
    previous_timeout = connection.gettimeout()
    try:
        with target.open("xb") as file:
            remaining = request.size
            while remaining:
                timeout = (request.admit_before_ns - time.monotonic_ns()) / 1_000_000_000
                if timeout <= 0:
                    raise TimeoutError("File upload deadline expired")
                connection.settimeout(timeout)
                chunk = connection.recv(min(remaining, 64 * 1024))
                if not chunk:
                    raise ValueError("Incomplete file stream")
                file.write(chunk)
                remaining -= len(chunk)
        target.chmod(0o444)
    finally:
        connection.settimeout(previous_timeout)


def read_status_request(connection: socket.socket, *, app_uid: int) -> str:
    request = _read_request(connection, app_uid)
    if (not isinstance(request, dict) or request.keys() != {"op", "run_id"}
            or request["op"] != "status" or not valid_run_id(request["run_id"])):
        raise ValueError("invalid runner status request")
    return request["run_id"]


def send_status(connection: socket.socket, run_id: str, *, settled: bool) -> None:
    body = json.dumps({"run_id": run_id, "status": "settled" if settled else "unknown"},
                      separators=(",", ":")).encode("utf-8")
    connection.settimeout(_READ_SECONDS)
    connection.sendall(_HEADER.pack(len(body)) + body)


def _grant_access(path: Path, app_uid: int, mode: str) -> None:
    subprocess.run(["/usr/bin/setfacl", "-m", f"u:{app_uid}:{mode}", "--", path],
                   stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=2)


@contextmanager
def listen(runtime: Path, app_uid: int, *, name: str = "control.sock"):
    info = runtime.lstat()
    # The ACL for traversal adds the group execute mask on a restart.
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) not in {0o700, 0o710}):
        raise RuntimeError("Runner socket directory is not private")
    path = runtime / name
    try:
        old = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
            raise RuntimeError("Refusing to replace an unexpected runner socket path")
        path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        try:
            path.chmod(0o600)
            _grant_access(runtime, app_uid, "--x")
            _grant_access(path, app_uid, "rw-")
            listener.listen(8)
            yield listener
        finally:
            path.unlink(missing_ok=True)
