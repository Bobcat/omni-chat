"""Read a local request for the fixed Python fixture. This does not launch it."""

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


def read_fixture_request(connection: socket.socket, *, app_uid: int) -> FixtureRequest:
    """Check OS credentials and read exactly one length-prefixed request."""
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

    request = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(request, dict) or request.keys() != _REQUEST_FIELDS:
        raise ValueError("invalid fixture request fields")
    if request["op"] != "run" or request["profile"] != "python-fixture":
        raise ValueError("unsupported fixture request")
    run_id = request["run_id"]
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("invalid fixture run ID")
    admit_before = request["admit_before_ns"]
    now = time.monotonic_ns()
    if type(admit_before) is not int or not now < admit_before <= now + _MAX_ADMISSION_NS:
        raise ValueError("invalid fixture admission deadline")
    return FixtureRequest(run_id, admit_before)
