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
from uuid import uuid4

from app.conversation.controller import Conversation
from app.conversation.store import ChatStore
from app.main import GUEST_COOKIE, app
from app.tools.contract import MalformedToolArguments, ToolError
from app.tools.python_probe import PythonProbe
from app.upstreams.python_probe import PythonProbeRunner
from runner import fixture_ipc, launcher, recovery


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
        self.lab = self.root / "lab"
        wire = self.lab / "wire"
        wire.mkdir(parents=True)
        self.path = wire / "probe.sock"
        self.status_path = self.root / "control.sock"
        self.status = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        self.status.bind(str(self.status_path))

    def runner(self, uid=None):
        return PythonProbeRunner(self.path, os.geteuid() if uid is None else uid, self.status_path, os.geteuid())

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

        runner = self.runner(uid)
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

    def test_is_off_without_opt_in_and_separate_accounts(self):
        def account(name):
            return SimpleNamespace(pw_uid={"omnichat-runner": 1001, "omnichat-status": 1002}[name])

        with (
            patch("app.upstreams.python_probe.pwd.getpwnam", side_effect=account),
            patch("app.upstreams.python_probe.os.geteuid", return_value=1000),
        ):
            for candidate in ("", "true", str(self.path)):
                self.assertIsNone(PythonProbeRunner.configured(candidate))
            runner = PythonProbeRunner.configured("1")
            self.assertEqual((runner.runner_uid, runner.status_uid), (1001, 1002))
        for uid in (0, 1001, 1002):
            with (
                patch("app.upstreams.python_probe.pwd.getpwnam", side_effect=account),
                patch("app.upstreams.python_probe.os.geteuid", return_value=uid),
            ):
                self.assertIsNone(PythonProbeRunner.configured("1"))
        with patch("app.upstreams.python_probe.pwd.getpwnam", side_effect=KeyError):
            self.assertIsNone(PythonProbeRunner.configured("1"))

    def test_absent_socket_regular_file_and_symlink_are_unavailable(self):
        runner = self.runner()
        self.assertFalse(runner.available)
        self.path.touch()
        self.assertFalse(runner.available)
        self.path.unlink()
        resolved = self.root / "real.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(resolved))
            self.path.symlink_to(resolved)
            self.assertFalse(runner.available)

    def test_socket_directory_cannot_be_a_symlink(self):
        runner = self.runner()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.path))
            self.assertTrue(runner.available)
            for directory in (self.path.parent,):
                with self.subTest(directory=directory.name):
                    moved = directory.with_name("moved-" + directory.name)
                    directory.rename(moved)
                    directory.symlink_to(moved, target_is_directory=True)
                    try:
                        self.assertFalse(runner.available)
                    finally:
                        directory.unlink()
                        moved.rename(directory)

    def test_socket_directory_must_belong_to_its_service(self):
        runner = self.runner()
        lstat = Path.lstat
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.path))
            for foreign in (self.path.parent, self.status_path.parent):
                def check_owner(path):
                    info = lstat(path)
                    if path == foreign:
                        return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1)
                    return info

                with self.subTest(foreign=foreign.name), patch.object(Path, "lstat", check_owner):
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

    async def test_success_releases_the_slot_for_another_fixed_request(self):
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
            deadline = asyncio.get_running_loop().time() + 30
            self.assertEqual(await runner.run(deadline), "385")
            self.assertTrue(runner.available)
            self.assertEqual(await runner.run(deadline), "385")
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(requests[0]["run_id"], requests[1]["run_id"])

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
        cases = ("wrong id", "wrong output", "extra field", "duplicate field", "early reply", "oversized", "EOF",
                 "refusal for wrong id", "unknown refusal", "extra refusal field")
        for issue in cases:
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
                elif issue == "refusal for wrong id":
                    result = {"run_id": "1" * 32, "status": "not_admitted", "reason": "expired"}
                elif issue == "unknown refusal":
                    result = {"run_id": request["run_id"], "status": "not_admitted", "reason": "unknown"}
                elif issue == "extra refusal field":
                    result = {"run_id": request["run_id"], "status": "not_admitted", "reason": "expired", "extra": True}
                if issue == "duplicate field":
                    body = json.dumps(result).removesuffix("}").encode() + b', "stdout": "385"}'
                    writer.write(LENGTH.pack(len(body)) + body)
                elif issue == "oversized":
                    body = json.dumps(result).encode().ljust(1025, b" ")
                    writer.write(LENGTH.pack(len(body)) + body)
                elif issue != "EOF":
                    writer.write(frame(result))
                await writer.drain()

            with self.subTest(issue=issue):
                async with self.listen(respond) as runner:
                    with self.assertRaisesRegex(ToolError, "valid result"):
                        await runner.run(asyncio.get_running_loop().time() + 2)
                    self.assertFalse(runner.available)

    @unittest.skipIf(os.geteuid() == 0, "The launcher refuses root as the app")
    async def test_real_launcher_refusals_release_the_slot_without_retry(self):
        uid = os.geteuid()
        for expired, message in ((True, "admission deadline"), (False, "receipt limit")):
            with self.subTest(expired=expired), TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as listener:
                root = Path(directory)
                state, unit = root / "state", root / "unit"
                state.mkdir(mode=0o700)
                unit.mkdir()
                with recovery.locked_state(state):
                    settled = recovery.recover(state, unit)
                    if not expired:
                        recovery.reserve(state, "1" * 32)
                        recovery.recover(state, unit)

                run_socket = root / "run.sock"
                listener.bind(str(run_socket))
                listener.listen(1)
                listener.settimeout(3)
                runner = PythonProbeRunner(run_socket, uid, self.status_path, uid)

                def serve():
                    connection, _ = listener.accept()
                    with connection:
                        launcher._serve(connection, root, uid)

                # Advance only the launcher's admission clock past the app's window.
                clock = SimpleNamespace(monotonic=time.monotonic,
                                        monotonic_ns=lambda: time.monotonic_ns() + (4_000_000_000 if expired else 0))
                with (
                    patch.object(fixture_ipc, "time", clock),
                    patch.object(launcher, "STATE", state),
                    patch.object(launcher, "_MAX_RECEIPTS", 1),
                    patch.object(launcher, "_run_job", side_effect=AssertionError("refused job started")) as job,
                ):
                    serving = asyncio.create_task(asyncio.to_thread(serve))
                    try:
                        with self.assertRaisesRegex(ToolError, message):
                            await runner.run(asyncio.get_running_loop().time() + 2)
                    finally:
                        await serving
                    job.assert_not_called()
                self.assertTrue(runner.available)
                self.assertEqual(list((state / "pending").iterdir()), [])
                self.assertEqual(list((state / "runs").iterdir()), [])
                self.assertEqual([path.name for path in settled.iterdir()], [] if expired else ["1" * 32])
                listener.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    listener.accept()

    async def test_timeout_closes_socket_and_disables_the_probe(self):
        closed = asyncio.Event()

        async def respond(reader, writer):
            await receive(reader)
            self.assertEqual(await reader.read(), b"")
            closed.set()

        for seconds, runner_timeout in ((0.2, 14.0), (10.0, 0.2)):
            with self.subTest(turn_budget=seconds), patch("app.upstreams.python_probe._TIMEOUT_S", runner_timeout):
                closed.clear()
                async with self.listen(respond) as runner:
                    with self.assertRaisesRegex(ToolError, "timed out"):
                        await asyncio.wait_for(runner.run(asyncio.get_running_loop().time() + seconds), timeout=1)
                    self.assertFalse(runner.available)
                    await asyncio.wait_for(closed.wait(), timeout=1)

    async def test_unknown_run_blocks_new_work_until_its_matching_status_settles(self):
        received, closed = asyncio.Event(), asyncio.Event()
        replies = []

        async def respond(reader, writer):
            await receive(reader)
            received.set()
            self.assertEqual(await reader.read(), b"")
            closed.set()

        async def status(reader, writer):
            try:
                request = await receive(reader)
                self.assertEqual(request, {"op": "status", "run_id": run_id})
                writer.write(frame(replies.pop(0)))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        self.status.close()
        self.status_path.unlink()
        async with self.listen(respond) as runner, await asyncio.start_unix_server(status, path=self.status_path):
            loop = asyncio.get_running_loop()
            task = asyncio.create_task(runner.run(loop.time() + 2))
            try:
                await asyncio.wait_for(received.wait(), timeout=1)
                run_id = runner.pending
                with self.assertRaisesRegex(ToolError, "not available"):
                    await runner.run(loop.time() + 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            await asyncio.wait_for(closed.wait(), timeout=1)
            self.assertFalse(runner.available)
            for record in ({"run_id": run_id, "status": "unknown"},
                           {"run_id": "0" * 32, "status": "settled"}):
                replies.append(record)
                await runner.refresh()
                self.assertFalse(runner.available)
            replies.append({"run_id": run_id, "status": "settled"})
            await runner.refresh()
            self.assertTrue(runner.available)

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

    async def test_http_disconnect_closes_the_probe_socket(self):
        for version in ("2.3", "2.4"):
            with self.subTest(version=version):
                await self.check_http_disconnect(version)

    async def check_http_disconnect(self, version):
        received, closed, disconnect = asyncio.Event(), asyncio.Event(), asyncio.Event()
        events = []
        body_sent = False

        async def respond(reader, writer):
            await receive(reader)
            received.set()
            self.assertEqual(await reader.read(), b"")
            closed.set()

        async def stream_reply(messages, **kwargs):
            self.assertEqual(kwargs["tools"], [PythonProbe.definition])
            yield CALL

        async def asgi_receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": b'{"text":"Run the fixed Python probe."}'}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def asgi_send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                events.extend(json.loads(line) for line in message["body"].splitlines())

        store = ChatStore(self.root / "chats.sqlite3")
        chat = str(uuid4())
        owner, token = store.create_chat(None, chat, "test-model")
        path = f"/api/conversations/{chat}/messages"
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": version},
            "http_version": "1.1", "method": "POST", "scheme": "https", "path": path,
            "query_string": b"", "server": ("testserver", 443),
            "headers": [(b"host", b"testserver"), (b"origin", b"https://testserver"),
                        (b"content-type", b"application/json"), (b"cookie", f"{GUEST_COOKIE}={token}".encode())],
        }

        async with self.listen(respond) as runner:
            with patch.dict(app.state._state, {
                "chat_store": store, "conversations": {}, "web_search": None, "transcription": None,
                "python_probe": runner, "llm_pool": SimpleNamespace(stream_reply=stream_reply),
            }):
                reply = asyncio.create_task(app(scope, asgi_receive, asgi_send))
                try:
                    await asyncio.wait_for(received.wait(), timeout=2)
                    disconnect.set()
                    await asyncio.wait_for(closed.wait(), timeout=2)
                    await asyncio.wait_for(reply, timeout=2)
                finally:
                    if not reply.done():
                        reply.cancel()
                        await asyncio.gather(reply, return_exceptions=True)
        self.assertEqual(events, [{"type": "tool_call", "id": "probe", "name": "python_probe", "status": "started"}])
        self.assertFalse(runner.available)
        self.assertEqual(store.turns(owner, chat), [])
