import asyncio
import json
import os
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException, Request

from app.main import inspect_upload
from app.upstreams import local_runner
from app.upstreams.mp3_probe import Mp3Probe
from runner import fixture_ipc, launcher, mp3_profile, recovery


_RUN_ID = "a" * 32


def _header(**overrides):
    return {
        "op": "run", "profile": "mp3-inspection", "run_id": _RUN_ID,
        "admit_before_ns": time.monotonic_ns() + 1_000_000_000, "size": 1, **overrides,
    }


def _frame(request):
    body = json.dumps(request).encode()
    return struct.pack("!I", len(body)) + body


class Mp3ProtocolTests(unittest.TestCase):
    def test_only_bounded_audio_bytes_are_accepted(self):
        for changes in ({"path": "/test"}, {"code": "test"}, {"size": fixture_ipc.MAX_MP3_BYTES + 1},
                        {"size": True}, {"size": 0}, {"size": -1}, {"profile": "python-fixture"}):
            with self.subTest(changes=changes):
                client, runner = socket.socketpair()
                with client, runner, self.assertRaises(ValueError):
                    client.sendall(_frame(_header(**changes)))
                    fixture_ipc.read_mp3_request(runner, app_uid=os.geteuid())

    def test_wrong_peer_and_late_admission_are_rejected(self):
        client, runner = socket.socketpair()
        with client, runner, self.assertRaises(PermissionError):
            fixture_ipc.read_mp3_request(runner, app_uid=os.geteuid() + 1)
        client, runner = socket.socketpair()
        with client, runner, self.assertRaises(fixture_ipc.ExpiredFixtureRequest):
            client.sendall(_frame(_header(admit_before_ns=time.monotonic_ns() - 1)))
            fixture_ipc.read_mp3_request(runner, app_uid=os.geteuid())

    def test_incomplete_stream_cannot_start_a_sandbox(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            state.mkdir(mode=0o700)
            unit = root / "unit"
            unit.mkdir()
            recovery.recover(state, unit, receipt_mode=0o710)
            client, runner = socket.socketpair()
            with (
                client, runner, patch.object(launcher, "STATE", state),
                patch.object(launcher, "UNIT", unit), patch.object(launcher.subprocess, "Popen") as start,
            ):
                client.sendall(_frame(_header(size=2)) + b"x")
                client.shutdown(socket.SHUT_WR)
                launcher._serve(runner, root, os.geteuid(), mp3=True)
                start.assert_not_called()
                self.assertEqual(list((state / "runs").iterdir()), [])
                self.assertTrue(recovery.is_settled(state / "settled", _RUN_ID))

    def test_settling_mp3_leaves_the_other_profile_alone(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            state.mkdir(mode=0o700)
            unit = root / "unit"
            unit.mkdir()
            recovery.recover(state, unit, receipt_mode=0o710)
            other = "b" * 32
            for run_id in (_RUN_ID, other):
                recovery.reserve(state, run_id)
                (state / "runs" / run_id).mkdir(mode=0o700)
                (unit / f"run-{run_id}").mkdir()
            with patch.object(recovery, "stop_group", side_effect=lambda group, _: group.rmdir()) as stop:
                recovery.settle_run(state, unit, _RUN_ID)
            self.assertEqual(stop.call_args.args[0], unit / f"run-{_RUN_ID}")
            self.assertFalse((state / "runs" / _RUN_ID).exists())
            self.assertTrue(recovery.is_settled(state / "settled", _RUN_ID))
            self.assertTrue((state / "runs" / other).is_dir())
            self.assertTrue((state / "pending" / other).is_file())
            self.assertFalse(recovery.is_settled(state / "settled", other))

    def test_guest_output_preserves_duration_policy(self):
        for duration, outcome in (
            ("2.4", {"status": "ok", "duration_ms": 2400}),
            ("7200.000", {"status": "ok", "duration_ms": 7200000}),
            ("7200.001", {"status": "too_long"}),
            ("N/A", {"status": "invalid_mp3"}),
            ("NaN", {"status": "invalid_mp3"}),
        ):
            with self.subTest(duration=duration):
                output = json.dumps({"format": {"format_name": "mp3", "duration": duration}}).encode()
                self.assertEqual(mp3_profile.outcome(b"ready\n" + output + b"\nstatus 0\n"), outcome)
        self.assertEqual(mp3_profile.outcome(b"ready\n{\n\n}\nstatus 1\n"), {"status": "invalid_mp3"})
        self.assertIsNone(mp3_profile.outcome(b"ready\nstatus 127\n"))
        self.assertIsNone(mp3_profile.outcome(b"ready\nnot structured output\nstatus 0\n"))

    def test_wrong_ffprobe_hash_fails_closed(self):
        with TemporaryDirectory() as directory:
            assets = Path(directory)
            (assets / "ffprobe").write_bytes(b"not the pinned parser")
            with patch.object(launcher.fixed_profile, "trusted_file"), self.assertRaisesRegex(RuntimeError, "does not match"):
                launcher._verify_mp3_asset(assets)


class Mp3ClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "mp3.sock"
        self.audio = self.root / "app-private.mp3"
        self.audio.write_bytes(b"test bytes")

    async def test_availability_waits_for_socket_directory_access(self):
        # A launcher may have bound the socket before granting traversal.
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.path))
            probe = Mp3Probe(self.path, os.geteuid())
            with patch.object(Path, "lstat", side_effect=PermissionError):
                self.assertFalse(probe.available)
            self.assertTrue(probe.available)

    async def _run_against(self, response, **options):
        observed = asyncio.get_running_loop().create_future()

        async def handler(reader, writer):
            try:
                size, = struct.unpack("!I", await reader.readexactly(4))
                request = json.loads(await reader.readexactly(size))
                raw = await reader.readexactly(request["size"])
                observed.set_result((request, raw))
                writer.write(_frame(response(request)))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        listener = await asyncio.start_unix_server(handler, path=self.path)
        async with listener:
            probe = Mp3Probe(self.path, os.geteuid())
            if expected := options.get("error"):
                with self.assertRaises(expected):
                    await probe.duration(self.audio)
            else:
                self.assertEqual(await probe.duration(self.audio), 2400)
            request, raw = await asyncio.wait_for(observed, 1)
            self.assertEqual(request.keys(), {"op", "profile", "size", "run_id", "admit_before_ns"})
            self.assertEqual(raw, self.audio.read_bytes())

    async def test_only_bytes_and_fixed_header_cross_the_socket(self):
        await self._run_against(lambda req: {"run_id": req["run_id"], "status": "ok", "duration_ms": 2400})

    async def test_untrusted_reply_cannot_report_success(self):
        await self._run_against(lambda req: {"run_id": req["run_id"], "status": "ok", "duration_ms": True}, error=OSError)

    async def test_invalid_audio_maps_to_input_error(self):
        await self._run_against(lambda req: {"run_id": req["run_id"], "status": "invalid_mp3"}, error=ValueError)

    async def test_socket_identity_checked_before_any_upload_bytes(self):
        seen = asyncio.get_running_loop().create_future()

        async def handler(reader, writer):
            try:
                seen.set_result(await reader.read())
            finally:
                writer.close()
                await writer.wait_closed()

        listener = await asyncio.start_unix_server(handler, path=self.path)
        async with listener:
            with (
                patch.object(local_runner, "socket_exists", return_value=True),
                self.assertRaises(local_runner.RunnerIdentityError),
            ):
                await Mp3Probe(self.path, os.geteuid() + 1).duration(self.audio)
            self.assertEqual(await asyncio.wait_for(seen, 1), b"")

    async def test_http_disconnect_closes_mp3_socket(self):
        uploaded, disconnect, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def handler(reader, writer):
            try:
                size, = struct.unpack("!I", await reader.readexactly(4))
                request = json.loads(await reader.readexactly(size))
                self.assertEqual(await reader.readexactly(request["size"]), b"test bytes")
                uploaded.set()
                self.assertEqual(await reader.read(), b"")
                closed.set()
            finally:
                writer.close()
                await writer.wait_closed()

        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        listener = await asyncio.start_unix_server(handler, path=self.path)
        async with listener:
            request = Request({"type": "http"}, receive=receive)
            probe = Mp3Probe(self.path, os.geteuid())
            service = SimpleNamespace(inspect_audio=probe.duration)
            task = asyncio.create_task(inspect_upload(request, service, self.audio))
            try:
                await asyncio.wait_for(uploaded.wait(), 1)
                disconnect.set()
                with self.assertRaises(HTTPException) as rejection:
                    await asyncio.wait_for(task, 1)
                self.assertEqual(rejection.exception.status_code, 499)
                await asyncio.wait_for(closed.wait(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
