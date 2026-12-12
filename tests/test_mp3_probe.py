import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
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

from app.main import while_connected
from app.upstreams.runner import ipc
from app.upstreams.runner.client import Mp3InspectionClient
from runner import ipc as runner_ipc
from runner import launcher, recovery
from runner.profiles import mp3 as mp3_profile
from runner.sandbox import bundle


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
    def test_mp3_refusal_identifies_its_profile_in_the_journal(self):
        client, runner = socket.socketpair()
        with client, runner, redirect_stderr(StringIO()) as log:
            client.sendall(_frame(_header(size=0)))
            launcher._serve(runner, Path("/unused"), os.geteuid(), mp3=True)
        self.assertIn("MP3 request rejected", log.getvalue())

    def test_only_bounded_audio_bytes_are_accepted(self):
        for changes in ({"path": "/test"}, {"code": "test"}, {"size": runner_ipc.MAX_MP3_BYTES + 1},
                        {"size": True}, {"size": 0}, {"size": -1}, {"profile": "python-fixture"}):
            with self.subTest(changes=changes):
                client, runner = socket.socketpair()
                with client, runner, self.assertRaises(ValueError):
                    client.sendall(_frame(_header(**changes)))
                    runner_ipc.read_mp3_request(runner, app_uid=os.geteuid())

    def test_wrong_peer_and_late_admission_are_rejected(self):
        client, runner = socket.socketpair()
        with client, runner, self.assertRaises(PermissionError):
            runner_ipc.read_mp3_request(runner, app_uid=os.geteuid() + 1)
        client, runner = socket.socketpair()
        with client, runner, self.assertRaises(runner_ipc.ExpiredJobRequest):
            client.sendall(_frame(_header(admit_before_ns=time.monotonic_ns() - 1)))
            runner_ipc.read_mp3_request(runner, app_uid=os.geteuid())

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
                self.assertEqual(list((state / "pending-mp3").iterdir()), [])
                self.assertFalse(recovery.is_settled(state / "settled", _RUN_ID))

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
                recovery.reserve(state, run_id, mp3=run_id == _RUN_ID)
                (state / "runs" / run_id).mkdir(mode=0o700)
                (unit / f"run-{run_id}").mkdir()
            with patch.object(recovery, "stop_group", side_effect=lambda group, _: group.rmdir()) as stop:
                recovery.settle_run(state, unit, _RUN_ID, mp3=True)
            self.assertEqual(stop.call_args.args[0], unit / f"run-{_RUN_ID}")
            self.assertFalse((state / "runs" / _RUN_ID).exists())
            self.assertFalse(recovery.is_settled(state / "settled", _RUN_ID))
            self.assertEqual(list((state / "pending-mp3").iterdir()), [])
            self.assertTrue((state / "runs" / other).is_dir())
            self.assertTrue((state / "pending" / other).is_file())
            self.assertFalse(recovery.is_settled(state / "settled", other))

    def test_guest_output_preserves_duration_policy(self):
        for duration, outcome in (
            ("2.4", {"status": "ok", "duration_ms": 2400}),
            ("7200.000", {"status": "ok", "duration_ms": 7200000}),
            ("7200.001", {"status": "too_long"}),
            ("1e308", {"status": "too_long"}),
            ("N/A", {"status": "invalid_mp3"}),
            ("NaN", {"status": "invalid_mp3"}),
        ):
            with self.subTest(duration=duration):
                output = json.dumps({"format": {"format_name": "mp3", "duration": duration}}).encode()
                self.assertEqual(mp3_profile.outcome(b"ready\n" + output + b"\nstatus 0\n"), outcome)
        self.assertEqual(mp3_profile.outcome(b"ready\n{\n\n}\nstatus 1\n"), {"status": "invalid_mp3"})
        self.assertIsNone(mp3_profile.outcome(b"ready\nstatus 127\n"))
        self.assertIsNone(mp3_profile.outcome(b"ready\nnot structured output\nstatus 0\n"))
        self.assertIsNone(mp3_profile.outcome(b'{"format":{}}\nstatus 0\n'))
        self.assertIsNone(mp3_profile.outcome(b'ready\n{"format":{}}\nstatus 1\n'))
        self.assertEqual(mp3_profile.outcome(
            b'ready\n{"format":{"format_name":"wav","duration":"2.4"}}\nstatus 0\n'), {"status": "invalid_mp3"})

    def test_mp3_serves_at_python_receipt_cap_and_replies_only_after_cleanup(self):
        for output, expected in (
            (b'ready\n{"format":{"format_name":"mp3","duration":"2.4"}}\nstatus 0\n',
             {"status": "ok", "duration_ms": 2400}),
            (b"ready\ninvalid guest result\nstatus 0\n", {"status": "unavailable"}),
        ):
            with self.subTest(expected=expected), TemporaryDirectory() as directory:
                root = Path(directory)
                state, unit = root / "state", root / "unit"
                state.mkdir(mode=0o700)
                unit.mkdir()
                recovery.recover(state, unit)
                python_id = "b" * 32
                recovery.reserve(state, python_id)
                recovery.settle_run(state, unit, python_id)
                (root / "out").write_bytes(output)
                (root / "err").write_bytes(b"private test bytes")
                client, runner = socket.socketpair()
                with (
                    client, runner, (root / "out").open("rb") as stdout, (root / "err").open("rb") as stderr,
                    patch.object(launcher, "STATE", state), patch.object(launcher, "UNIT", unit),
                    patch.object(launcher, "_MAX_RECEIPTS", 1),
                    patch.object(launcher, "_account", return_value=SimpleNamespace(pw_dir="/not-used")),
                    patch.object(launcher.subprocess, "Popen") as start,
                    patch.object(recovery, "stop_group") as stop,
                    patch.object(launcher, "_reply", wraps=launcher._reply) as reply,
                    redirect_stderr(StringIO()) as log, redirect_stdout(StringIO()),
                ):
                    start.return_value.stdout = stdout
                    start.return_value.stderr = stderr
                    start.return_value.poll.return_value = 0
                    start.return_value.returncode = 0

                    def remove(group, _):
                        self.assertTrue((state / "pending-mp3" / _RUN_ID).is_file())
                        self.assertTrue((state / "runs" / _RUN_ID / "input.mp3").is_file())
                        reply.assert_not_called()
                        for item in group.iterdir():
                            item.unlink()
                        group.rmdir()

                    stop.side_effect = remove
                    client.sendall(_frame(_header()) + b"x")
                    launcher._serve(runner, root, os.geteuid(), mp3=True)
                    start.assert_called_once()
                    stop.assert_called_once()
                    reply.assert_called_once_with(runner, {"run_id": _RUN_ID, **expected})
                    self.assertNotIn("private test bytes", log.getvalue())
                    self.assertEqual(list((state / "pending-mp3").iterdir()), [])
                    self.assertEqual(list((state / "runs").iterdir()), [])
                    self.assertEqual(list((state / "settled").iterdir()), [state / "settled" / python_id])

    def test_wrong_ffprobe_hash_fails_closed(self):
        with TemporaryDirectory() as directory:
            assets = Path(directory)
            (assets / "ffprobe").write_bytes(b"not the pinned parser")
            with patch.object(bundle, "trusted_file"), self.assertRaisesRegex(RuntimeError, "does not match"):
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
            probe = Mp3InspectionClient(self.path, os.geteuid())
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
                reply = response(request)
                writer.write(reply if isinstance(reply, bytes) else _frame(reply))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        listener = await asyncio.start_unix_server(handler, path=self.path)
        async with listener:
            probe = Mp3InspectionClient(self.path, os.geteuid())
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

    async def test_malformed_reply_is_runner_failure_not_invalid_input(self):
        broken_json = struct.pack("!I", 1) + b"{"
        await self._run_against(lambda _: broken_json, error=OSError)

    async def test_empty_and_oversize_staged_uploads_do_not_contact_runner(self):
        probe = Mp3InspectionClient(self.path, os.geteuid())
        with (
            patch.object(ipc, "socket_exists", return_value=True),
            patch.object(ipc, "connect") as connect,
            patch("app.upstreams.runner.client.MAX_AUDIO_BYTES", 1),
        ):
            with self.assertRaises(OSError):
                await probe.duration(self.audio)
            self.audio.write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "not a readable MP3"):
                await probe.duration(self.audio)
            connect.assert_not_called()

    async def test_truncated_staged_upload_closes_the_socket_without_success(self):
        data_received = asyncio.get_running_loop().create_future()

        async def handler(reader, writer):
            try:
                size, = struct.unpack("!I", await reader.readexactly(4))
                request = json.loads(await reader.readexactly(size))
                data_received.set_result((request["size"], await reader.read()))
            finally:
                writer.close()
                await writer.wait_closed()

        send = ipc.send

        async def truncate_after_header(peer, request):
            await send(peer, request)
            self.audio.write_bytes(b"short")

        listener = await asyncio.start_unix_server(handler, path=self.path)
        async with listener:
            with patch.object(ipc, "send", side_effect=truncate_after_header):
                with self.assertRaisesRegex(OSError, "Incomplete staged audio"):
                    await Mp3InspectionClient(self.path, os.geteuid()).duration(self.audio)
            self.assertEqual(await asyncio.wait_for(data_received, 1), (10, b"short"))

    async def test_reply_must_match_its_run_and_bounded_duration(self):
        for result in (
            {"status": "ok", "duration_ms": 7_200_001},
            {"run_id": "0" * 32, "status": "ok", "duration_ms": 2400},
            {"run_id": "0" * 32, "status": "invalid_mp3"},
            {"run_id": "0" * 32, "status": "too_long"},
        ):
            with self.subTest(result=result):
                await self._run_against(lambda req: {"run_id": req["run_id"], **result}, error=OSError)

    async def test_one_upload_waits_and_a_third_is_refused(self):
        probe = Mp3InspectionClient(self.path, os.geteuid())
        first_started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def inspect(path):
            calls.append(path)
            if len(calls) == 1:
                first_started.set()
                await release.wait()
            return 2400

        with patch.object(ipc, "socket_exists", return_value=True), patch.object(probe, "_inspect", side_effect=inspect):
            first = asyncio.create_task(probe.duration(self.audio))
            await asyncio.wait_for(first_started.wait(), 1)
            second = asyncio.create_task(probe.duration(self.root / "second"))
            try:
                await asyncio.sleep(0)
                self.assertFalse(second.done())
                with self.assertRaises(OSError):
                    await probe.duration(self.root / "third")
                self.assertEqual(calls, [self.audio])
                release.set()
                self.assertEqual(await asyncio.wait_for(asyncio.gather(first, second), 1), [2400, 2400])
            finally:
                first.cancel()
                second.cancel()
                await asyncio.gather(first, second, return_exceptions=True)

    async def test_timeout_while_waiting_does_not_dispatch(self):
        probe = Mp3InspectionClient(self.path, os.geteuid())
        async with probe._slot:
            with (
                patch.object(ipc, "socket_exists", return_value=True),
                patch("app.upstreams.runner.client._MP3_TIMEOUT_S", 0.01),
                patch.object(probe, "_inspect") as inspect,
                self.assertRaises(TimeoutError),
            ):
                await probe.duration(self.audio)
            inspect.assert_not_called()
        self.assertEqual(probe._in_flight, 0)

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
                patch.object(ipc, "socket_exists", return_value=True),
                self.assertRaises(ipc.RunnerIdentityError),
            ):
                await Mp3InspectionClient(self.path, os.geteuid() + 1).duration(self.audio)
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
            probe = Mp3InspectionClient(self.path, os.geteuid())
            task = asyncio.create_task(while_connected(request, probe.duration(self.audio)))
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
