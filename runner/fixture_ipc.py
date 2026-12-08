"""Bounded local wire format for the runner and the fixed lab fixture."""

from dataclasses import dataclass
import json
import re
import socket
import struct
import time


_HEADER = struct.Struct("!I")
_PEER_CREDENTIALS = struct.Struct("=iII")
_MAX_REQUEST_BYTES = 1024
_READ_SECONDS = 1.0
_MAX_ADMISSION_NS = 5_000_000_000
_REQUEST_FIELDS = {"op", "profile", "run_id", "admit_before_ns"}
_RUN_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class FixtureRequest:
    run_id: str
    admit_before_ns: int


class ExpiredFixtureRequest(ValueError):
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


def _read_request(connection: socket.socket, app_uid: int):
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
        if not 0 < size <= _MAX_REQUEST_BYTES:
            raise ValueError("invalid fixture request size")
        body = _read_exact(connection, size, deadline)
    finally:
        connection.settimeout(previous_timeout)

    return json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)


def valid_run_id(run_id) -> bool:
    return isinstance(run_id, str) and _RUN_ID.fullmatch(run_id) is not None


def read_fixture_request(connection: socket.socket, *, app_uid: int) -> FixtureRequest:
    """Check OS credentials and read exactly one length-prefixed request."""
    request = _read_request(connection, app_uid)
    if not isinstance(request, dict) or request.keys() != _REQUEST_FIELDS:
        raise ValueError("invalid fixture request fields")
    if request["op"] != "run" or request["profile"] != "python-fixture":
        raise ValueError("unsupported fixture request")
    run_id = request["run_id"]
    if not valid_run_id(run_id):
        raise ValueError("invalid fixture run ID")
    admit_before = request["admit_before_ns"]
    now = time.monotonic_ns()
    if type(admit_before) is not int or not 0 < admit_before <= now + _MAX_ADMISSION_NS:
        raise ValueError("invalid fixture admission deadline")
    if admit_before <= now:
        raise ExpiredFixtureRequest(run_id)
    return FixtureRequest(run_id, admit_before)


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
