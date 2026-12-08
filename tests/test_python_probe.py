import asyncio
from contextlib import aclosing, asynccontextmanager
import json
import os
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, PropertyMock, patch

from app.conversation.controller import Conversation
from app.tools.contract import MalformedToolArguments, ToolError
from app.tools.python_probe import PythonProbe
from app.upstreams.python_probe import PythonProbeRunner


CALL = [{"type": "function", "id": "probe", "function": {"name": "python_probe", "arguments": "{}"}}]
LENGTH = struct.Struct("!I")


async def receive(reader):
    size, = LENGTH.unpack(await reader.readexactly(LENGTH.size))
    return json.loads(await reader.readexactly(size))


def frame(payload):
    body = json.dumps(payload).encode()
    return LENGTH.pack(len(body)) + body


class PythonProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "probe.sock"

    @asynccontextmanager
    async def listen(self, respond, *, uid=None):
        sessions = []

        async def handler(reader, writer):
            try:
                await respond(reader, writer)
            finally:
                writer.close()
                await writer.wait_closed()

        def accept(reader, writer):
            sessions.append(asyncio.create_task(handler(reader, writer)))

        runner = PythonProbeRunner(self.path, os.geteuid() if uid is None else uid)
        try:
            async with await asyncio.start_unix_server(accept, path=self.path):
                yield runner
            await asyncio.wait_for(asyncio.gather(*sessions), timeout=1)
        finally:
            for session in sessions:
                if not session.done():
                    session.cancel()
            await asyncio.gather(*sessions, return_exceptions=True)
            self.path.unlink(missing_ok=True)

    def test_is_off_without_the_expected_path_and_separate_accounts(self):
        path = "/tmp/omnichat-python-socket.Abc123/wire/fixture.sock"
        account = SimpleNamespace(pw_uid=1001)
        with (
            patch("app.upstreams.python_probe.pwd.getpwnam", return_value=account),
            patch("app.upstreams.python_probe.os.geteuid", return_value=1000),
        ):
            for candidate in ("", "/run/omnichat-runner/control.sock", str(self.path), path + "/../fixture.sock"):
                self.assertIsNone(PythonProbeRunner.configured(candidate))
            self.assertEqual(PythonProbeRunner.configured(path).runner_uid, 1001)
        for uid in (0, 1001):
            with (
                patch("app.upstreams.python_probe.pwd.getpwnam", return_value=account),
                patch("app.upstreams.python_probe.os.geteuid", return_value=uid),
            ):
                self.assertIsNone(PythonProbeRunner.configured(path))
        with patch("app.upstreams.python_probe.pwd.getpwnam", side_effect=KeyError):
            self.assertIsNone(PythonProbeRunner.configured(path))

    def test_absent_socket_regular_file_and_symlink_are_unavailable(self):
        runner = PythonProbeRunner(self.path, os.geteuid())
        self.assertFalse(runner.available)
        self.path.touch()
        self.assertFalse(runner.available)
        self.path.unlink()
        resolved = self.root / "real.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(resolved))
            self.path.symlink_to(resolved)
            self.assertFalse(runner.available)

    def test_schema_has_no_parameters_and_extra_arguments_are_refused(self):
        runner = SimpleNamespace(available=True, run=AsyncMock())
        tool = PythonProbe(runner)
        self.assertEqual(tool.definition["function"]["parameters"],
                         {"type": "object", "properties": {}, "additionalProperties": False})
        for arguments in ('{"code":"print(1)"}', '{"path":"input.txt"}', "[]", "null", ""):
            with self.subTest(arguments=arguments), self.assertRaises(MalformedToolArguments):
                tool.prepare(arguments)
        self.assertEqual(tool.prepare("{}").run, runner.run)
        self.assertFalse(tool.available)
        with self.assertRaises(ToolError):
            tool.prepare("{}")
        runner.run.assert_not_called()

    async def test_only_fixed_request_is_sent_once_and_result_is_returned(self):
        requests = []

        async def respond(reader, writer):
            request = await receive(reader)
            requests.append(request)
            self.assertEqual(set(request), {"op", "profile", "run_id", "admit_before_ns"})
            self.assertEqual((request["op"], request["profile"]), ("run", "python-fixture"))
            self.assertRegex(request["run_id"], r"^[0-9a-f]{32}$")
            self.assertLessEqual(request["admit_before_ns"] - time.monotonic_ns(), 3_000_000_000)
            writer.write(frame({"run_id": request["run_id"], "status": "ok", "stdout": "385"}))
            await writer.drain()

        async with self.listen(respond) as runner:
            self.assertTrue(runner.available)
            deadline = asyncio.get_running_loop().time() + 2
            self.assertEqual(await runner.run(deadline), "385")
            self.assertFalse(runner.available)
            with self.assertRaisesRegex(ToolError, "not available"):
                await runner.run(deadline)
        self.assertEqual(len(requests), 1)

    async def test_wrong_peer_receives_no_request(self):
        drained = []
        closed = asyncio.Event()

        async def respond(reader, writer):
            drained.append(await reader.read())
            closed.set()

        async with self.listen(respond, uid=os.geteuid() + 1) as runner:
            self.assertFalse(runner.available)
            with (
                patch.object(PythonProbeRunner, "available", new_callable=PropertyMock, return_value=True),
                self.assertRaisesRegex(ToolError, "identity"),
            ):
                await runner.run(asyncio.get_running_loop().time() + 2)
            await asyncio.wait_for(closed.wait(), timeout=1)
        self.assertEqual(drained, [b""])

    async def test_invalid_or_incomplete_response_is_an_error_without_retry(self):
        for issue in ("wrong id", "wrong output", "extra field", "duplicate field", "early reply", "oversized", "EOF"):
            async def respond(reader, writer):
                request = await receive(reader)
                result = {"run_id": request["run_id"], "status": "ok", "stdout": "385"}
                if issue == "wrong id":
                    result["run_id"] = "1" * 32
                elif issue == "wrong output":
                    result["stdout"] = "386"
                elif issue == "extra field":
                    result["extra"] = "unexpected"
                elif issue == "early reply":
                    result["status"] = "ready"
                if issue == "duplicate field":
                    body = json.dumps(result).removesuffix("}").encode() + b', "stdout": "385"}'
                    writer.write(LENGTH.pack(len(body)) + body)
                elif issue != "EOF":
                    writer.write(LENGTH.pack(1025) if issue == "oversized" else frame(result))
                await writer.drain()

            with self.subTest(issue=issue):
                async with self.listen(respond) as runner:
                    with self.assertRaisesRegex(ToolError, "valid result"):
                        await runner.run(asyncio.get_running_loop().time() + 2)
                    self.assertFalse(runner.available)

    async def test_timeout_closes_socket_and_disables_the_probe(self):
        closed = asyncio.Event()

        async def respond(reader, writer):
            await receive(reader)
            self.assertEqual(await reader.read(), b"")
            closed.set()

        async with self.listen(respond) as runner:
            with self.assertRaisesRegex(ToolError, "timed out"):
                await runner.run(asyncio.get_running_loop().time() + 0.2)
            self.assertFalse(runner.available)
            await asyncio.wait_for(closed.wait(), timeout=1)

    async def test_cancelling_the_conversation_closes_the_probe_socket(self):
        received, closed = asyncio.Event(), asyncio.Event()

        async def respond(reader, writer):
            await receive(reader)
            received.set()
            self.assertEqual(await reader.read(), b"")
            closed.set()

        async def stream_reply(messages, **kwargs):
            self.assertEqual(kwargs["tools"], [PythonProbe.definition])
            yield CALL

        conversation = Conversation()
        pool = SimpleNamespace(stream_reply=stream_reply)
        async with self.listen(respond) as runner:
            async with aclosing(conversation.reply(pool, "Run the fixed Python probe.", extra_tools=[PythonProbe(runner)])) as events:
                self.assertEqual((await anext(events))["status"], "started")
                pending = asyncio.create_task(anext(events))
                try:
                    await asyncio.wait_for(received.wait(), timeout=1)
                finally:
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                await asyncio.wait_for(closed.wait(), timeout=1)
            self.assertFalse(conversation.active)
            self.assertFalse(runner.available)
