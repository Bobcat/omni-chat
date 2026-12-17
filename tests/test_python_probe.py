import asyncio
from contextlib import aclosing, asynccontextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import struct
import threading
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from uuid import uuid4

from starlette.requests import Request

from app.conversation.controller import Conversation
from app.conversation.store import ChatStore
from app.main import GUEST_COOKIE, app, is_direct_local_request
from app.tools.bash import Bash
from app.tools.contract import Completed, MalformedToolArguments, PreparedCall, ToolError
from app.tools.run_python import RunPython
from app.upstreams.runner.client import PythonRunnerClient, RunnerError, _MAX_PYTHON_REPLY
from runner import ipc, launcher, recovery
from tests.sandbox.python_fixture_client import PythonFixtureClient


def python_call(code, call_id="python"):
    return {"type": "function", "id": call_id,
            "function": {"name": "run_python", "arguments": json.dumps({"code": code})}}


CALL = [python_call("print(333833500)")]
CODE = "print(385)"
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

    def runner(self, uid=None, *, fixture=False):
        client = PythonFixtureClient if fixture else PythonRunnerClient
        return client(self.path, os.geteuid() if uid is None else uid)

    @asynccontextmanager
    async def listen(self, respond, *, uid=None, fixture=False):
        sessions = []

        async def handler(reader, writer):
            try:
                await respond(reader, writer)
            finally:
                writer.close()
                await writer.wait_closed()

        def accept(reader, writer):
            sessions.append(asyncio.create_task(handler(reader, writer)))

        runner = self.runner(uid, fixture=fixture)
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
            return SimpleNamespace(pw_uid={"omnichat-runner": 1001}[name])

        with (
            patch("app.upstreams.runner.client.pwd.getpwnam", side_effect=account),
            patch("app.upstreams.runner.client.os.geteuid", return_value=1000),
        ):
            for candidate in ("", "true", str(self.path)):
                self.assertIsNone(PythonRunnerClient.configured(candidate))
            runner = PythonRunnerClient.configured("1")
            self.assertEqual(runner.runner_uid, 1001)
            fixture = PythonFixtureClient.for_smoke_test()
            self.assertEqual((runner.path.name, fixture.path.name), ("python.sock", "run.sock"))
        for uid in (0, 1001):
            with (
                patch("app.upstreams.runner.client.pwd.getpwnam", side_effect=account),
                patch("app.upstreams.runner.client.os.geteuid", return_value=uid),
            ):
                self.assertIsNone(PythonRunnerClient.configured("1"))
        with patch("app.upstreams.runner.client.pwd.getpwnam", side_effect=KeyError):
            self.assertIsNone(PythonRunnerClient.configured("1"))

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
            def check_owner(path):
                info = lstat(path)
                if path == self.path.parent:
                    return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1)
                return info

            with patch.object(Path, "lstat", check_owner):
                self.assertFalse(runner.available)

    def test_pilot_schema_refuses_extra_duplicate_and_oversize_arguments(self):
        runner = SimpleNamespace(available=True, run=AsyncMock())
        self.assertEqual(RunPython.definition["function"]["parameters"]["required"], ["code"])
        for arguments in ('{"code":"1","code":"2"}', '{"code":"1","path":"input.txt"}', "[]", "null", "",
                          json.dumps({"code": "é" * 2049}), json.dumps({"code": "\ud800"})):
            with self.subTest(arguments=arguments), self.assertRaises(MalformedToolArguments):
                RunPython(runner).prepare(arguments)
        tool = RunPython(runner)
        for number in range(8):
            tool.prepare(json.dumps({"code": f"print({number})"}))
        self.assertFalse(tool.available)
        with self.assertRaises(ToolError):
            tool.prepare('{"code":"print(3)"}')
        runner.run.assert_not_called()

    def test_pilot_denies_proxy_nonlocal_and_wrong_listener_requests(self):
        scope = {"type": "http", "path": "/", "scheme": "http", "server": ("127.0.0.1", 8016),
                 "client": ("127.0.0.1", 52900), "headers": [(b"host", b"127.0.0.1:8016")]}
        self.assertTrue(is_direct_local_request(Request(scope)))
        for override in (
            {"server": ("127.0.0.1", 8006)}, {"server": ("127.0.0.1", 8027)},
            {"scheme": "https"}, {"client": ("192.0.2.1", 52900)},
            {"headers": [(b"host", b"127.0.0.1:8027")]},
            {"headers": [(b"host", b"chat.omniscripta.com")]},
            {"headers": [*scope["headers"], (b"x-forwarded-proto", b"https")]},
            {"headers": [*scope["headers"], (b"forwarded", b"proto=https")]},
            {"headers": [*scope["headers"], (b"host", b"chat.omniscripta.com")]},
        ):
            with self.subTest(override=override):
                self.assertFalse(is_direct_local_request(Request({**scope, **override})))

    async def test_pilot_results_reach_model_in_call_order_without_exposing_code_in_activity(self):
        requested = []
        calls = [python_call("print(111)"), python_call("print(222)", "next")]
        expected = ["111\n", "222\n"]
        reasoning = "Use Python for both calculations."

        async def respond(reader, writer):
            request = await receive(reader)
            self.assertEqual(request["profile"], "python-text")
            requested.append(request["code"])
            writer.write(frame({"run_id": request["run_id"], "status": "ok", "stdout": expected[len(requested) - 1]}))
            await writer.drain()

        async def stream_reply(messages, **kwargs):
            if not requested:
                self.assertEqual(kwargs["tools"], [RunPython.definition])
                yield "I'll calculate both."
                yield {"type": "model_reasoning", "text": reasoning}
                yield calls
            else:
                self.assertEqual(kwargs["tools"], [RunPython.definition])
                self.assertEqual(messages[-3]["reasoning_content"], reasoning)
                self.assertEqual([json.loads(message["content"]) for message in messages if message["role"] == "tool"],
                                 [{"stdout": stdout} for stdout in expected])
                yield "The results are 111 and 222."
                yield {"type": "model_reasoning", "text": "Combine the tool results."}

        saved = []
        conversation = Conversation(save_turn=saved.append)
        history = [
            {"role": "user", "content": "Calculate both."},
            {"role": "assistant", "content": "I'll calculate both.", "tool_calls": calls},
            *(
                {"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"stdout": stdout})}
                for call, stdout in zip(calls, expected)
            ),
            {"role": "assistant", "content": "The results are 111 and 222."},
        ]

        async def follow_up(messages, **kwargs):
            self.assertEqual(messages[:-2], history)
            self.assertEqual(messages[-2]["role"], "system")
            self.assertEqual(messages[-1], {"role": "user", "content": "An unrelated question."})
            self.assertEqual(kwargs["tools"], [RunPython.definition])
            yield "A new answer."
            yield {"type": "model_reasoning", "text": "Answer the new question."}

        async with self.listen(respond) as runner:
            events = [event async for event in conversation.reply(
                SimpleNamespace(stream_reply=stream_reply), "Calculate both.", handlers=[RunPython(runner)],
            )]
            self.assertEqual(conversation.messages, history)
            follow_up_events = [event async for event in conversation.reply(
                SimpleNamespace(stream_reply=follow_up), "An unrelated question.", handlers=[RunPython(runner)],
            )]
        self.assertTrue(all("reasoning_content" not in message for message in conversation.messages))
        self.assertEqual(requested, ["print(111)", "print(222)"])
        activity = [event for event in events if event["type"] == "tool_call"]
        self.assertEqual([event["status"] for event in activity], ["started", "started", "completed", "completed"])
        self.assertTrue(all("arguments" not in event and "stdout" not in event for event in activity))
        self.assertFalse(any(event["type"] == "tool_call" for event in follow_up_events))
        self.assertEqual(saved[0].assistant, "I'll calculate both.\n\nThe results are 111 and 222.")
        restored = Conversation()
        restored.restore(saved[:1])
        self.assertEqual(restored.messages, [
            {"role": "user", "content": "Calculate both."},
            {"role": "assistant", "content": saved[0].assistant},
        ])

    async def test_history_keeps_a_python_error_as_a_closed_tool_result(self):
        runner = SimpleNamespace(available=True, run=AsyncMock(side_effect=RunnerError("Python timed out.")))
        requests = []

        async def stream_reply(messages, **kwargs):
            requests.append(list(messages))
            if len(requests) == 1:
                yield CALL
            else:
                yield "A reply without a new tool call."

        conversation = Conversation()
        pool = SimpleNamespace(stream_reply=stream_reply)
        for text in ("Try the calculation.", "Change the subject."):
            events = [event async for event in conversation.reply(pool, text, handlers=[RunPython(runner)])]
            self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(requests[-1][1:3], [
            {"role": "assistant", "content": "", "tool_calls": CALL},
            {"role": "tool", "tool_call_id": CALL[0]["id"], "content": '{"error": "Python timed out."}'},
        ])
        runner.run.assert_awaited_once()

    async def test_tool_error_during_prepare_keeps_plain_history(self):
        runner = SimpleNamespace(available=True, run=AsyncMock())
        conversation = Conversation()

        async def stream_reply(messages, **kwargs):
            if messages[-1]["role"] == "user":
                self.assertIn(RunPython.definition, kwargs["tools"])
                runner.available = False
                yield CALL
            else:
                self.assertEqual(messages[-1], {
                    "role": "tool", "tool_call_id": CALL[0]["id"],
                    "content": '{"error": "Python is temporarily unavailable."}',
                })
                yield "Python was unavailable."

        pool = SimpleNamespace(stream_reply=stream_reply)
        events = [event async for event in conversation.reply(pool, "Run a calculation.", handlers=[RunPython(runner)])]
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(conversation.messages, [
            {"role": "user", "content": "Run a calculation."},
            {"role": "assistant", "content": "Python was unavailable."},
        ])
        runner.run.assert_not_awaited()

    async def test_pilot_reads_full_output_and_releases_the_slot_after_failure(self):
        stdout = "\t" * 4096
        replies = iter((
            {"status": "ok", "stdout": stdout}, {"status": "failed", "reason": "runtime_failed"},
            {"status": "failed", "reason": "failed", "diagnostic": "KeyError on line 7: 'bedrag'"},
            {"status": "failed", "reason": "failed", "diagnostic": "é" * 257},
            {"status": "failed", "reason": "deadline"},
            {"status": "failed", "reason": "invalid_output"},
            {"status": "failed", "reason": "failed", "diagnostic": "RuntimeError: wrapper error"},
            {"status": "not_admitted", "reason": "expired"},
        ))

        async def respond(reader, writer):
            request = await receive(reader)
            writer.write(frame({"run_id": request["run_id"], **next(replies)}))
            await writer.drain()

        async with self.listen(respond) as runner:
            deadline = asyncio.get_running_loop().time() + 2
            self.assertEqual(await runner.run(deadline, code="print(1)"), stdout)
            with self.assertRaisesRegex(RunnerError, "could not complete its setup"):
                await runner.run(deadline, code="print(2)")
            with self.assertRaisesRegex(RunnerError, "did not complete successfully") as failure:
                await runner.run(deadline, code="print(3)")
            self.assertEqual(failure.exception.diagnostic, "KeyError on line 7: 'bedrag'")
            with self.assertRaisesRegex(RunnerError, "did not return a valid result"):
                await runner.run(deadline, code="print(4)")
            for message in ("Bash timed out.", "Bash returned invalid text.", "Bash did not complete successfully.",
                            "Bash did not start before its admission deadline."):
                with self.assertRaises(RunnerError) as failure:
                    await runner.run(deadline, code="print(5)", name="Bash")
                self.assertEqual(str(failure.exception), message)
                self.assertIsNone(failure.exception.diagnostic)
            self.assertTrue(runner.available)

    async def test_csv_and_model_code_are_sent_as_one_python_job(self):
        data = b"one,two\nred,blue\n"
        code = "print(open('/input.csv').readlines()[1].strip())"

        async def respond(reader, writer):
            request = await receive(reader)
            self.assertEqual(request["profile"], "python-csv")
            self.assertEqual(request["code"], code)
            self.assertEqual(request["size"], len(data))
            self.assertEqual(await reader.readexactly(len(data)), data)
            writer.write(frame({"run_id": request["run_id"], "status": "ok", "stdout": "red,blue\n"}))
            await writer.drain()

        with BytesIO(data) as source:
            async with self.listen(respond) as runner:
                deadline = asyncio.get_running_loop().time() + 2
                self.assertEqual(await runner.run(deadline, code=code, csv_input=(source, len(data))), "red,blue\n")

    async def test_early_csv_refusal_including_wrong_run_id(self):
        data = b"x" * (1024 * 1024)
        for reason, matches, message in (
            ("expired", True, "CSV inspection did not start before its admission deadline"),
            ("receipt_limit", True, "CSV inspection did not start because its receipt limit was reached"),
            ("expired", False, "The CSV inspection runner did not return a valid result"),
        ):
            async def refuse(reader, writer):
                request = await receive(reader)
                self.assertEqual((request["profile"], request["size"]), ("csv-inspection", len(data)))
                writer.transport.pause_reading()
                run_id = request["run_id"] if matches else "0" * 32
                writer.write(frame({"run_id": run_id, "status": "not_admitted", "reason": reason}))
                await writer.drain()

            with self.subTest(reason=reason, matches=matches), BytesIO(data) as source:
                async with self.listen(refuse) as runner:
                    with self.assertRaisesRegex(RunnerError, message):
                        await runner.inspect_csv(asyncio.get_running_loop().time() + 2, source, len(data))
                    self.assertLess(source.tell(), len(data))
                    self.assertTrue(runner.available)

    async def test_short_csv_stream_closes_the_socket_without_success(self):
        received = asyncio.get_running_loop().create_future()

        async def respond(reader, writer):
            request = await receive(reader)
            received.set_result((request["size"], await reader.read()))

        with BytesIO(b"one") as source:
            async with self.listen(respond) as runner:
                with self.assertRaisesRegex(RunnerError, "valid result"):
                    await runner.inspect_csv(asyncio.get_running_loop().time() + 2, source, 8)
                self.assertTrue(runner.available)
                self.assertEqual(await asyncio.wait_for(received, timeout=1), (8, b"one"))

    async def test_csv_refusal_remains_readable_after_connection_reset(self):
        loop = asyncio.get_running_loop()
        sendall = loop.sock_sendall
        refused = asyncio.Event()
        data = b"one,two\n"

        async def refuse(reader, writer):
            request = await receive(reader)
            writer.write(frame({"run_id": request["run_id"], "status": "not_admitted", "reason": "expired"}))
            await writer.drain()
            refused.set()

        async def reset_during_upload(peer, chunk):
            if chunk == data:
                await refused.wait()
                raise ConnectionResetError("CSV peer closed before reading the file")
            await sendall(peer, chunk)

        with BytesIO(data) as source, patch.object(loop, "sock_sendall", side_effect=reset_during_upload):
            async with self.listen(refuse) as runner:
                with self.assertRaisesRegex(RunnerError, "CSV inspection did not start before its admission deadline"):
                    await runner.inspect_csv(loop.time() + 2, source, len(data))
                self.assertTrue(runner.available)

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

        async with self.listen(respond, fixture=True) as runner:
            self.assertTrue(runner.available)
            deadline = asyncio.get_running_loop().time() + 30
            self.assertEqual(await runner.run_fixture(deadline), "385")
            self.assertTrue(runner.available)
            self.assertEqual(await runner.run_fixture(deadline), "385")
        self.assertEqual(len(requests), 2)
        self.assertNotEqual(requests[0]["run_id"], requests[1]["run_id"])

    async def test_fixed_fixture_refuses_any_other_output(self):
        async def respond(reader, writer):
            request = await receive(reader)
            writer.write(frame({"run_id": request["run_id"], "status": "ok", "stdout": "386"}))
            await writer.drain()

        async with self.listen(respond, fixture=True) as runner:
            with self.assertRaisesRegex(RunnerError, "valid result"):
                await runner.run_fixture(asyncio.get_running_loop().time() + 2)
            self.assertTrue(runner.available)

    async def test_wrong_peer_receives_no_request(self):
        drained = []
        closed = asyncio.Event()

        async def respond(reader, writer):
            drained.append(await reader.read())
            closed.set()

        async with self.listen(respond, uid=os.geteuid() + 1) as runner:
            self.assertFalse(runner.available)
            with (
                patch.object(PythonRunnerClient, "available", new_callable=PropertyMock, return_value=True),
                self.assertRaisesRegex(RunnerError, "identity"),
            ):
                await runner.run(asyncio.get_running_loop().time() + 2, code=CODE)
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
                    result["stdout"] = "\x1b[0m"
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
                    writer.write(LENGTH.pack(_MAX_PYTHON_REPLY + 1))
                elif issue != "EOF":
                    writer.write(frame(result))
                await writer.drain()

            with self.subTest(issue=issue):
                async with self.listen(respond) as runner:
                    with self.assertRaisesRegex(RunnerError, "valid result"):
                        await runner.run(asyncio.get_running_loop().time() + 2, code=CODE)
                    self.assertTrue(runner.available)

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

                run_socket = root / "python.sock"
                listener.bind(str(run_socket))
                listener.listen(1)
                listener.settimeout(3)
                runner = PythonRunnerClient(run_socket, uid)

                def serve():
                    connection, _ = listener.accept()
                    with connection:
                        launcher._serve(connection, root, uid, pilot=True)

                # Advance only the launcher's admission clock past the app's window.
                clock = SimpleNamespace(monotonic=time.monotonic,
                                        monotonic_ns=lambda: time.monotonic_ns() + (4_000_000_000 if expired else 0))
                with (
                    patch.object(ipc, "time", clock),
                    patch.object(launcher, "STATE", state),
                    patch.object(launcher, "_MAX_RECEIPTS", 1),
                    patch.object(launcher, "_run_job", side_effect=AssertionError("refused job started")) as job,
                ):
                    serving = asyncio.create_task(asyncio.to_thread(serve))
                    try:
                        with self.assertRaisesRegex(RunnerError, message):
                            await runner.run(asyncio.get_running_loop().time() + 2, code=CODE)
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

    async def test_timeout_closes_socket_and_releases_the_client(self):
        closed = asyncio.Event()

        async def respond(reader, writer):
            await receive(reader)
            self.assertEqual(await reader.read(), b"")
            closed.set()

        for seconds, runner_timeout in ((0.2, 14.0), (10.0, 0.2)):
            with self.subTest(turn_budget=seconds), patch("app.upstreams.runner.client._PYTHON_TIMEOUT_S", runner_timeout):
                closed.clear()
                async with self.listen(respond) as runner:
                    with self.assertRaisesRegex(RunnerError, "timed out"):
                        await asyncio.wait_for(runner.run(asyncio.get_running_loop().time() + seconds, code=CODE), timeout=1)
                    self.assertTrue(runner.available)
                    await asyncio.wait_for(closed.wait(), timeout=1)

    async def test_waiting_request_can_expire_or_be_cancelled_before_connecting(self):
        received, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def respond(reader, writer):
            request = await receive(reader)
            requests.append(request["code"])
            received.set()
            await release.wait()
            writer.write(frame({"run_id": request["run_id"], "status": "ok", "stdout": "385"}))
            await writer.drain()

        async with self.listen(respond) as runner:
            loop = asyncio.get_running_loop()
            task = asyncio.create_task(runner.run(loop.time() + 3, code=CODE))
            try:
                await asyncio.wait_for(received.wait(), timeout=1)
                active_id = runner.active_run_id
                self.assertIsNotNone(active_id)
                self.assertTrue(runner.available)
                waiting = asyncio.create_task(runner.run(loop.time() + 2, code="print(1)"))
                await asyncio.sleep(0)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                with self.assertRaisesRegex(RunnerError, "did not start before its admission deadline"):
                    await runner.run(loop.time() + .05, code="print(2)")
                self.assertEqual(runner.active_run_id, active_id)
                self.assertEqual(requests, [CODE])
            finally:
                release.set()
                self.assertEqual(await task, "385")
            self.assertIsNone(runner.active_run_id)
            self.assertEqual(await runner.run(loop.time() + 2, code="print(3)"), "385")
        self.assertEqual(requests, [CODE, "print(3)"])

    async def test_two_chats_keep_bash_and_python_available_while_they_share_a_runner(self):
        first_running, release_first = asyncio.Event(), asyncio.Event()
        requests = []

        async def respond(reader, writer):
            request = await receive(reader)
            requests.append(request["code"])
            if len(requests) == 1:
                first_running.set()
                await release_first.wait()
            writer.write(frame({"run_id": request["run_id"], "status": "ok", "stdout": "385"}))
            await writer.drain()

        async def first_reply(messages, **_):
            yield CALL if messages[-1]["role"] == "user" else "Calculation complete."

        async def search(_deadline):
            return {"result": "Fixture search result"}

        search_tool = SimpleNamespace(available=True, definition={"function": {"name": "search"}},
                                      prepare=lambda _: PreparedCall(search), finish=Completed)
        search_call = {"type": "function", "id": "search", "function": {"name": "search", "arguments": "{}"}}
        shell_call = {"type": "function", "id": "shell",
                      "function": {"name": "bash", "arguments": json.dumps({"command": "printf 385"})}}
        shell_requested = asyncio.Event()

        async def second_reply(messages, **kwargs):
            if messages[-1]["role"] == "user":
                yield [search_call]
            elif messages[-1]["tool_call_id"] == "search":
                self.assertEqual([tool["function"]["name"] for tool in kwargs["tools"]],
                                 ["search", "run_python", "bash"])
                shell_requested.set()
                yield [shell_call]
            else:
                self.assertEqual(json.loads(messages[-1]["content"]), {"stdout": "385"})
                yield "Both calls complete."

        async def chat(stream_reply, handlers):
            pool = SimpleNamespace(stream_reply=stream_reply)
            return [event async for event in Conversation().reply(pool, "Use the tools.", handlers=handlers)]

        async with self.listen(respond) as runner, asyncio.TaskGroup() as chats:
            first = chats.create_task(chat(first_reply, [RunPython(runner)]))
            await asyncio.wait_for(first_running.wait(), timeout=1)
            second = chats.create_task(chat(second_reply, [search_tool, RunPython(runner), Bash(runner)]))
            try:
                await asyncio.wait_for(shell_requested.wait(), timeout=1)
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(second), timeout=.05)
                self.assertEqual(len(requests), 1)
            finally:
                release_first.set()

        self.assertEqual(first.result()[-1], {"type": "done"})
        self.assertEqual(second.result()[-1], {"type": "done"})
        self.assertIn(repr("printf 385"), requests[1])

    @unittest.skipIf(os.geteuid() == 0, "The launcher refuses root as the app")
    async def test_launcher_serializes_python_and_csv_through_cleanup_after_timeout(self):
        uid = os.geteuid()
        loop = asyncio.get_running_loop()
        data = b"one,two\n"
        for first_csv in (False, True):
            with self.subTest(first_csv=first_csv), TemporaryDirectory() as directory:
                root = Path(directory)
                state, unit = root / "state", root / "unit"
                state.mkdir(mode=0o700)
                unit.mkdir()
                recovery.recover(state, unit)

                run_path = root / "python.sock"
                cleanup_waiting, cleanup_release = threading.Event(), threading.Event()
                jobs = []

                def run_job(connection, _assets, request, _uid):
                    jobs.append(request.run_id)
                    if isinstance(request, ipc.CsvRequest):
                        self.assertEqual(connection.recv(request.size, socket.MSG_WAITALL), data)
                    if len(jobs) == 1:
                        self.assertEqual(connection.recv(1), b"")
                    return {"status": "ok", "stdout": "2 2"}

                def settle_run(*args, **kwargs):
                    if len(jobs) == 1:
                        cleanup_waiting.set()
                        self.assertTrue(cleanup_release.wait(3))
                    real_settle(*args, **kwargs)

                async def request(runner, csv, deadline):
                    if csv:
                        with BytesIO(data) as source:
                            return await runner.inspect_csv(deadline, source, len(data))
                    return await runner.run(deadline, code=CODE)

                real_settle = recovery.settle_run
                with socket.socket(socket.AF_UNIX) as listener:
                    listener.bind(str(run_path))
                    listener.listen(2)
                    listener.settimeout(3)
                    accept = Mock(side_effect=[None, None, StopIteration])

                    def receive_connection():
                        accept()
                        return listener.accept()

                    def serve():
                        with self.assertRaises(StopIteration):
                            launcher._listen(SimpleNamespace(accept=receive_connection), root, uid, pilot=True)

                    runner = PythonRunnerClient(run_path, uid)
                    with (
                        patch.object(launcher, "STATE", state),
                        patch.object(launcher, "UNIT", unit),
                        patch.object(launcher, "_run_job", side_effect=run_job),
                        patch.object(recovery, "settle_run", side_effect=settle_run),
                    ):
                        serving = asyncio.create_task(asyncio.to_thread(serve))
                        second = None
                        try:
                            with self.assertRaisesRegex(RunnerError, "timed out"):
                                await request(runner, first_csv, loop.time() + .2)
                            self.assertTrue(await asyncio.to_thread(cleanup_waiting.wait, 1))
                            second = asyncio.create_task(request(runner, not first_csv, loop.time() + 2))
                            # Give the next request time to connect and send while cleanup is blocked.
                            with self.assertRaises(TimeoutError):
                                await asyncio.wait_for(asyncio.shield(second), .05)
                            self.assertEqual(accept.call_count, 1)
                            self.assertEqual(len(jobs), 1)
                            cleanup_release.set()
                            self.assertEqual(await second, "2 2")
                        finally:
                            cleanup_release.set()
                            if second is not None and not second.done():
                                second.cancel()
                                await asyncio.gather(second, return_exceptions=True)
                            await serving
                self.assertEqual(len(jobs), 2)
                self.assertTrue(all(recovery.is_settled(state / "settled", job) for job in jobs))

    async def test_cancelling_the_conversation_closes_the_probe_socket(self):
        received, closed = asyncio.Event(), asyncio.Event()

        async def respond(reader, writer):
            await receive(reader)
            received.set()
            self.assertEqual(await reader.read(), b"")
            closed.set()

        async def stream_reply(messages, **kwargs):
            self.assertEqual(kwargs["tools"], [RunPython.definition])
            yield CALL

        conversation = Conversation()
        pool = SimpleNamespace(stream_reply=stream_reply)
        async with self.listen(respond) as runner:
            async with aclosing(conversation.reply(pool, "Run a calculation.", handlers=[RunPython(runner)])) as events:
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
            self.assertTrue(runner.available)
            self.assertEqual(conversation.messages, [])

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
            self.assertEqual(kwargs["tools"], [RunPython.definition])
            yield CALL

        async def asgi_receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": b'{"text":"Run a calculation."}'}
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
            "http_version": "1.1", "method": "POST", "scheme": "http", "path": path,
            "query_string": b"", "server": ("127.0.0.1", 8016), "client": ("127.0.0.1", 52900),
            "headers": [(b"host", b"127.0.0.1:8016"), (b"origin", b"http://127.0.0.1:8016"),
                        (b"content-type", b"application/json"), (b"cookie", f"{GUEST_COOKIE}={token}".encode())],
        }

        async with self.listen(respond) as runner:
            pool = SimpleNamespace(
                stream_reply=stream_reply,
                loaded_chat_models=AsyncMock(return_value={"test-model": {"ordered_system_messages": True}}),
            )
            with patch.dict(app.state._state, {
                "chat_store": store, "conversations": {}, "web_search": None, "transcription": None,
                "python_runner": runner, "llm_pool": pool,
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
        self.assertEqual(events, [{"type": "tool_call", "id": "python", "name": "run_python", "status": "started"}])
        self.assertFalse(runner.available)
        self.assertEqual(store.turns(owner, chat), [])
