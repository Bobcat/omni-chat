import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from runner import fixture_ipc


_NOW = 10_000_000_000
_ADMIT_BEFORE = _NOW + 1_000_000_000
_REQUEST = {
    "op": "run",
    "profile": "python-fixture",
    "run_id": "98ef2ff45aa146cd987d3f666a4388cb",
    "admit_before_ns": _ADMIT_BEFORE,
}


def frame(payload):
    return struct.pack("!I", len(payload)) + payload


@unittest.skipUnless(sys.platform == "linux", "SO_PEERCRED is a Linux socket option")
class FixtureIPCTests(unittest.TestCase):
    def test_denies_other_uid_before_reading_any_request(self):
        client, server = socket.socketpair()
        with client, server, patch.object(fixture_ipc, "_read_exact") as read:
            with self.assertRaises(PermissionError):
                fixture_ipc.read_fixture_request(server, app_uid=os.geteuid() + 1)
            read.assert_not_called()

    def test_denies_non_unix_stream(self):
        client, server = socket.socketpair(type=socket.SOCK_DGRAM)
        with client, server, self.assertRaisesRegex(PermissionError, "Unix stream"):
            fixture_ipc.read_fixture_request(server, app_uid=os.geteuid())

    @unittest.skipIf(os.geteuid() == 0, "The runner refuses root as the app")
    def test_accepts_fixed_request_from_expected_peer(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
            patch.object(fixture_ipc.time, "monotonic_ns", return_value=_NOW),
        ):
            address = str(Path(directory) / "runner.sock")
            listener.bind(address)
            listener.listen(1)
            client.connect(address)
            server, _ = listener.accept()
            with server:
                server.settimeout(4.0)
                client.sendall(frame(json.dumps(_REQUEST).encode()))
                self.assertEqual(
                    fixture_ipc.read_fixture_request(server, app_uid=os.geteuid()),
                    fixture_ipc.FixtureRequest(_REQUEST["run_id"], _ADMIT_BEFORE),
                )
                self.assertEqual(server.gettimeout(), 4.0)

    @unittest.skipIf(os.geteuid() == 0, "The runner refuses root as the app")
    def test_expired_request_has_a_validated_run_id(self):
        payload = {**_REQUEST, "admit_before_ns": _NOW}
        with self.assertRaises(fixture_ipc.ExpiredFixtureRequest) as refused:
            self.read_wire(frame(json.dumps(payload).encode()))
        self.assertEqual(refused.exception.run_id, _REQUEST["run_id"])

    @unittest.skipIf(os.geteuid() == 0, "The runner refuses root as the app")
    def test_rejects_bad_requests(self):
        cases = {
            "unknown operation": {**_REQUEST, "op": "exec"},
            "unknown profile": {**_REQUEST, "profile": "python"},
            "model code": {**_REQUEST, "code": "print(1)"},
            "host path": {**_REQUEST, "path": "/tmp/input"},
            "path in ID": {**_REQUEST, "run_id": "../run"},
            "non-positive deadline": {**_REQUEST, "admit_before_ns": 0},
            "too far ahead": {**_REQUEST, "admit_before_ns": _NOW + 5_000_000_001},
            "non-integer deadline": {**_REQUEST, "admit_before_ns": float(_ADMIT_BEFORE)},
            "missing field": {key: value for key, value in _REQUEST.items() if key != "run_id"},
            "non-object": [],
        }
        payloads = {name: json.dumps(value).encode() for name, value in cases.items()}
        encoded = json.dumps(_REQUEST).encode()
        payloads["duplicate field"] = b'{"profile":"python-fixture",' + encoded[1:]
        payloads["not UTF-8"] = b"\xff"
        for name, payload in payloads.items():
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as rejected:
                    self.read_wire(frame(payload))
                self.assertNotIsInstance(rejected.exception, fixture_ipc.ExpiredFixtureRequest)

    @unittest.skipIf(os.geteuid() == 0, "The runner refuses root as the app")
    def test_does_not_read_an_overlong_or_empty_frame(self):
        for size in (0, 1025):
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, "request size"):
                self.read_wire(struct.pack("!I", size))

    @unittest.skipIf(os.geteuid() == 0, "The runner refuses root as the app")
    def test_rejects_closed_connection_mid_frame(self):
        for partial in (b"\x00\x00", struct.pack("!I", 10) + b"{}"):
            with self.subTest(partial=partial), self.assertRaisesRegex(ValueError, "incomplete"):
                self.read_wire(partial)

    @unittest.skipIf(os.geteuid() == 0, "The runner refuses root as the app")
    def test_header_and_body_share_one_read_deadline(self):
        with (
            patch.object(fixture_ipc.time, "monotonic", side_effect=[0.0, 0.1, 0.9, 1.1]),
            self.assertRaisesRegex(TimeoutError, "request timed out"),
        ):
            self.read_wire(struct.pack("!I", 10) + b"{}")

    @unittest.skipIf(os.geteuid() == 0, "The runner refuses root as the app")
    def test_pilot_accepts_only_bounded_utf8_code_in_its_own_profile(self):
        body = {**_REQUEST, "profile": "python-text", "code": "# " + "é" * 2047}
        request = self.read_wire(frame(json.dumps(body).encode()), fixture_ipc.read_python_request)
        self.assertEqual(len(request.code), 4096)
        for invalid in (
            {**body, "code": body["code"] + "x"}, {**body, "code": "\ud800"}, {**body, "code": "\0"},
            {**body, "profile": "python-fixture"}, {**body, "path": "/home"}, {**body, "code": "  "},
        ):
            with self.subTest(case=invalid.keys()), self.assertRaises(ValueError):
                self.read_wire(frame(json.dumps(invalid).encode()), fixture_ipc.read_python_request)
        with self.assertRaises(fixture_ipc.ExpiredFixtureRequest):
            late = {**body, "admit_before_ns": _NOW}
            self.read_wire(frame(json.dumps(late).encode()), fixture_ipc.read_python_request)

    def read_wire(self, wire, read=fixture_ipc.read_fixture_request):
        client, server = socket.socketpair()
        with client, server, patch.object(fixture_ipc.time, "monotonic_ns", return_value=_NOW):
            client.sendall(wire)
            client.shutdown(socket.SHUT_WR)
            return read(server, app_uid=os.geteuid())
