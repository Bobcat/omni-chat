import asyncio
from contextlib import aclosing, asynccontextmanager
import json
import os
from pathlib import Path
import socket
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from uuid import uuid4

from starlette.requests import Request

from app.config import LIMITS
from app.conversation.controller import Conversation
from app.conversation.store import ChatStore
from app.files import TemporaryFiles
from app.main import GUEST_COOKIE, app, is_direct_local_request
from app.tools.bash import Bash
from app.tools.contract import MalformedToolArguments, ToolError
from app.tools.run_python import RunPython
from app.upstreams.sandbox.client import ProgramResult, SandboxError, SandboxPool
from app.upstreams.sandbox import files
from app.upstreams.sandbox.files import Entry
from test_chat_json import records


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


def program_reply(stdout, stderr="", exit_code=0):
    return {"status": "exited", "stdout": stdout, "stderr": stderr, "exit_code": exit_code, "files_size": 0,
            "stdout_truncated": False, "stderr_truncated": False, "stop_reason": None}


class SandboxPoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.lab = self.root / "lab"
        wire = self.lab / "wire"
        wire.mkdir(parents=True)
        self.path = wire / "probe.sock"


    def runner(self, uid=None):
        return SandboxPool(self.path, os.geteuid() if uid is None else uid)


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


    async def test_pilot_schema_refuses_malformed_arguments(self):
        runner = SimpleNamespace(available=True, run=AsyncMock())
        self.assertEqual(RunPython.definition["function"]["parameters"]["required"], ["code"])
        for arguments in ('{"code":"1","code":"2"}', '{"code":"1","path":"input.txt"}', "[]", "null", "",
                          json.dumps({"code": " " * 4097}), json.dumps({"code": "a" * 4096 + "\0"}),
                          json.dumps({"code": 42}), json.dumps({"code": "\ud800"})):
            with self.subTest(arguments=arguments), self.assertRaises(MalformedToolArguments):
                RunPython(runner, owner="guest").prepare(arguments)
        tool = RunPython(runner, owner="guest")
        for number in range(8):
            tool.prepare(json.dumps({"code": f"print({number})"}))
        self.assertIn("exhausted", tool.unavailable_reason)
        with self.assertRaises(ToolError):
            tool.prepare('{"code":"print(3)"}')
        runner.run.assert_not_called()

    async def test_both_tools_measure_utf8_after_decoding_json(self):
        runner = SimpleNamespace(available=True, run=AsyncMock(return_value=ProgramResult("ok")))
        for tool, field in ((RunPython, "code"), (Bash, "command")):
            handler = tool(runner, owner="guest")
            for size in (16_384, 16_385, 20_480):
                with self.subTest(tool=tool.__name__, size=size):
                    code = "#é".encode().ljust(size, b"x").decode()
                    await handler.prepare(json.dumps({field: code})).run()
                    self.assertEqual(runner.run.await_args.kwargs["code"], code)

    async def test_sandbox_client_rejects_oversize_programs_before_connecting(self):
        for profile in ("python", "bash"):
            with self.assertRaisesRegex(SandboxError, "Invalid .* code"):
                await self.runner().run(0, code="#" + "é" * 10_240, profile=profile, fairness_key="guest")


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


    @patch("app.conversation.controller.TOOL_HISTORY_MODE", "none")
    async def test_pilot_results_reach_model_in_call_order_without_exposing_code_in_activity(self):
        requested = []
        calls = [python_call("print(111)"), python_call("print(222)", "next")]
        expected = ["111\n", "222\n"]
        reasoning = "Use Python for both calculations."

        async def respond(reader, writer):
            request = await receive(reader)
            self.assertEqual(request["profile"], "python")
            self.assertNotIn("program", request)
            self.assertEqual(request["storage"], "volatile-v2")
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(reader.read(1), .01)
            writer.write(frame({"run_id": request["run_id"], "status": "admitted", "storage": "volatile-v2"}))
            await writer.drain()
            requested.append((await reader.readexactly(request["program_size"])).decode())
            writer.write(frame({"run_id": request["run_id"], **program_reply(expected[len(requested) - 1])}))
            await writer.drain()

        async def stream_reply(messages, **kwargs):
            if not requested:
                self.assertEqual(kwargs["tools"], [RunPython.definition])
                yield "I'll calculate both."
                yield {"type": "model_reasoning", "text": reasoning}
                yield calls
            else:
                self.assertEqual(kwargs["tools"], [RunPython.definition])
                self.assertEqual(messages[-3]["tool_calls"], calls)
                self.assertEqual(messages[-3]["reasoning_content"], reasoning)
                self.assertEqual([json.loads(message["content"]) for message in messages if message["role"] == "tool"],
                                 [{"stdout": stdout, "code_calls_remaining": 6} for stdout in expected])
                yield "The results are 111 and 222."
                yield {"type": "model_reasoning", "text": "Combine the tool results."}

        saved = []
        conversation = Conversation(save_turn=saved.append)
        history = [
            {"role": "user", "content": "Calculate both."},
            {"role": "assistant", "content": "I'll calculate both.\n\nThe results are 111 and 222."},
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
                SimpleNamespace(stream_reply=stream_reply), "Calculate both.", handlers=[RunPython(runner, owner="guest")],
            )]
            self.assertEqual(conversation._model_history("none"), history)
            follow_up_events = [event async for event in conversation.reply(
                SimpleNamespace(stream_reply=follow_up), "An unrelated question.", handlers=[RunPython(runner, owner="guest")],
            )]
        self.assertEqual(saved[0].rounds[0]["reasoning"]["head"], reasoning)
        self.assertNotIn(reasoning, repr(saved[0].for_browser()))
        self.assertEqual(requested, ["print(111)", "print(222)"])
        activity = [event for event in events if event["type"] == "tool_call"]
        self.assertEqual([event["status"] for event in activity], ["waiting", "waiting", "started", "completed", "started", "completed"])
        self.assertTrue(all("arguments" not in event and "stdout" not in event for event in activity))
        self.assertFalse(any(event["type"] == "tool_call" for event in follow_up_events))
        self.assertEqual(saved[0].assistant, "I'll calculate both.\n\nThe results are 111 and 222.")
        restored = Conversation(saved[:1])
        self.assertEqual(restored._model_history("none"), history)


    @patch("app.conversation.controller.TOOL_HISTORY_MODE", "none")
    async def test_python_error_reaches_only_the_active_turn(self):
        runner = SimpleNamespace(available=True, run=AsyncMock(side_effect=SandboxError("Python timed out.")))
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
            events = [event async for event in conversation.reply(pool, text, handlers=[RunPython(runner, owner="guest")])]
            self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(requests[1][-2:], [
            {"role": "assistant", "content": "", "tool_calls": CALL},
            {"role": "tool", "tool_call_id": CALL[0]["id"], "content": '{"error": "Python timed out.", "code_calls_remaining": 7}'},
        ])
        self.assertEqual(requests[2][:-2], [
            {"role": "user", "content": "Try the calculation."},
            {"role": "assistant", "content": "A reply without a new tool call."},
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
                self.assertEqual(messages[-1]["tool_call_id"], CALL[0]["id"])
                result = json.loads(messages[-1]["content"])
                self.assertEqual(result["error"], "Python is temporarily unavailable.")
                self.assertIn("Tools are closed", result["tool_status"])
                yield "Python was unavailable."

        pool = SimpleNamespace(stream_reply=stream_reply)
        events = [event async for event in conversation.reply(pool, "Run a calculation.", handlers=[RunPython(runner, owner="guest")])]
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(conversation._model_history("none"), [
            {"role": "user", "content": "Run a calculation."},
            {"role": "assistant", "content": "Python was unavailable."},
        ])
        runner.run.assert_not_awaited()


    async def test_each_program_has_its_own_timeout_and_can_recover(self):
        async def run(deadline, *, on_admitted, **kwargs):
            on_admitted()
            if kwargs["code"] == CODE:
                await asyncio.Event().wait()
            return ProgramResult("42")

        async def stream_reply(messages, **kwargs):
            if messages[-1]["role"] == "user":
                yield [python_call(CODE)]
            elif messages[-1]["tool_call_id"] == "python":
                self.assertIn("timed out", messages[-1]["content"])
                self.assertFalse(kwargs["tools_closed"])
                yield [python_call("print(42)", "retry")]
            else:
                self.assertEqual(json.loads(messages[-1]["content"])["stdout"], "42")
                yield "42"

        runner = SimpleNamespace(available=True, run=run)
        pool = SimpleNamespace(stream_reply=stream_reply)
        limits = LIMITS.model_copy(update={"code_timeout_s": 0.05})
        with patch("app.tools.run_python.LIMITS", limits):
            for spoken in (False, True):
                chat = Conversation()
                async with asyncio.timeout(2):
                    events = [event async for event in chat.reply(
                        pool, "Calculate.", spoken=spoken, handlers=[RunPython(runner, owner="guest")])]
                self.assertEqual(events[-1], {"type": "done"})
                self.assertEqual([t["outcome"] for t in chat.turns[0].tool_outcomes], ["failed", "succeeded"])

    async def test_cancelling_the_conversation_closes_the_probe_socket(self):
        for admitted in (False, True):
            with self.subTest(admitted=admitted):
                await self.cancel_program(admitted)

    async def cancel_program(self, admitted):
        received, closed = asyncio.Event(), asyncio.Event()

        async def respond(reader, writer):
            job = await receive(reader)
            if admitted:
                writer.write(frame({"run_id": job["run_id"], "status": "admitted", "storage": "volatile-v2"}))
                await reader.readexactly(job["program_size"])
            received.set()
            self.assertEqual(await reader.read(), b"")
            closed.set()

        async def stream_reply(messages, **kwargs):
            self.assertEqual(kwargs["tools"], [RunPython.definition])
            yield CALL

        conversation = Conversation()
        pool = SimpleNamespace(stream_reply=stream_reply)
        async with self.listen(respond) as runner:
            async with aclosing(conversation.reply(pool, "Run a calculation.", handlers=[RunPython(runner, owner="guest")])) as events:
                self.assertEqual(await anext(events), {"type": "model_round", "round": 1})
                self.assertEqual((await anext(events))["status"], "waiting")
                if admitted:
                    self.assertEqual((await asyncio.wait_for(anext(events), 1))["status"], "started")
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
            self.assertEqual(conversation.turns, [])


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
                loaded_chat_models=AsyncMock(return_value={
                    "test-model": {"ordered_system_messages": True, "max_output_tokens": 4096,
                                   "tool_loop_reasoning": "always"},
                }),
            )
            with patch.dict(app.state._state, {
                "chat_store": store, "conversations": {}, "web_search": None,
                "sandbox_pool": runner, "bash_enabled": False, "llm_pool": pool,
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
        self.assertEqual(events, [
            {"type": "model_round", "round": 1},
            {"type": "tool_call", "id": "python", "name": "run_python", "round": 1, "status": "waiting"},
        ])
        self.assertFalse(runner.available)
        self.assertEqual(store.turns(owner, chat), [])

    def test_pool_requires_a_separate_non_root_account(self):
        with patch("app.upstreams.sandbox.client.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=1001)):
            for app_uid in (0, 1000, 1001):
                with self.subTest(app_uid=app_uid), patch("os.geteuid", return_value=app_uid):
                    pool = SandboxPool.configured()
                    self.assertEqual(pool is not None, app_uid == 1000)
                    if pool is not None:
                        self.assertEqual(pool.path, Path("/run/sandbox-pool/pool.sock"))
                        self.assertEqual(pool.service_uid, 1001)
        with patch("app.upstreams.sandbox.client.pwd.getpwnam", side_effect=KeyError):
            self.assertIsNone(SandboxPool.configured())

    async def transfer(self, previous, fields, data=b"", profile="python", chat=None):
        async def respond(reader, writer):
            request = await receive(reader)
            self.assertEqual(request["profile"], profile)
            self.assertEqual(request["fairness_key"], "owner")
            snapshot = b"".join(files.request_parts(previous))
            self.assertEqual(request["files_size"], len(snapshot))
            self.assertEqual(request["chat_size"], len(chat or b""))
            self.assertNotIn("input/", repr(request))
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(reader.read(1), .01)
            run = {"run_id": request["run_id"]}
            writer.write(frame({**run, "status": "admitted", "storage": "volatile-v2"}))
            await writer.drain()
            self.assertEqual(await reader.readexactly(request["program_size"]), CODE.encode())
            self.assertEqual(await reader.readexactly(len(snapshot)), snapshot)
            if chat:
                self.assertEqual(await reader.readexactly(len(chat)), chat)
            reply = program_reply("kept", "warning", 1)
            del reply["files_size"]
            writer.write(frame({**run, **reply, **fields}) + data)
            await writer.drain()

        async with self.listen(respond) as sandbox:
            return await sandbox.run(asyncio.get_running_loop().time() + 2, profile=profile, code=CODE,
                                     fairness_key="owner", files=previous, chat_json=chat)

    async def test_chat_snapshot_has_its_own_budget_and_follows_the_file_records(self):
        chat = b"{}" + b" " * ((8 << 20) - 2)
        for profile in ("python", "bash"):
            result = await self.transfer((Entry("input/chat.json", b"upload", 0),),
                                         {"files_size": 0}, profile=profile, chat=chat)
            self.assertEqual(result.output, ())
        for invalid in (b"", chat + b" ", "invalid"):
            with self.assertRaisesRegex(ValueError, "chat snapshot"):
                await SandboxPool(Path("unused"), 1).run(0, code=CODE, fairness_key="owner", chat_json=invalid)

    async def test_both_profiles_receive_files_after_admission_and_return_the_new_tree(self):
        previous = (Entry("input/Q&A.pdf", b"\0\xff", 123), Entry("output/previous", b"old", 0))
        tree = (Entry("output/é + 1", None, -10), Entry("output/é + 1/file", b"\0\xfe" * 40000, 789),
                Entry("output/empty", b"", 0))
        data = b"".join(files.request_parts(tree))
        for profile in ("bash", "python"):
            result = await self.transfer(previous, {"files_size": len(data)}, data, profile)
            self.assertEqual(result.output, tree)
            self.assertIsNone(result.files_error)
            self.assertEqual((result.exit_code, result.stdout, result.stderr), (1, "kept", "warning"))
            self.assertNotIn("output/", repr(result))

    async def test_empty_output_is_distinct_from_discarded_or_stopped(self):
        previous = (Entry("output/old", b"old", 0),)
        deleted = await self.transfer(previous, {"files_size": 0})
        self.assertEqual(deleted.output, ())
        self.assertIsNone(deleted.files_error)
        for reason in ("invalid_tree", "unreadable", "quota", "deadline", "cancelled", "output_limit"):
            fields = ({"status": "stopped", "stop_reason": reason, "exit_code": None}
                      if reason in ("deadline", "cancelled", "output_limit") else {"files_error": reason})
            result = await self.transfer(previous, fields)
            self.assertIsNone(result.output)
            self.assertEqual(result.files_error, reason)
            self.assertEqual((result.stdout, result.stderr), ("kept", "warning"))

    async def test_invalid_or_truncated_transfers_fail_as_a_whole(self):
        for fields in ({}, {"files_size": True}, {"files_size": -1}, {"files_size": files.MAX_WIRE + 1},
                       {"files_error": "unknown"}, {"files_size": 0, "files_error": "quota"},
                       {"status": "stopped", "stop_reason": "deadline", "exit_code": None, "files_size": 0}):
            with self.subTest(fields=fields), self.assertRaises(SandboxError):
                await self.transfer((), fields)
        with self.assertRaises(SandboxError) as failure:
            await self.transfer((), {"files_size": 10}, b"short")
        self.assertEqual(failure.exception.reason, "disconnect")
        entry = b"".join(files.request_parts((Entry("output/a", b"x", 0),)))
        for data in (b"x", entry[:-1], entry * 2, entry.replace(b"output/a", b"input/ab"),
                     entry.replace(b"output/a", b"output/#"), entry.replace(b"output/a", b"output/\xff"),
                     files.HEADER.pack(10, -1, 0) + b"output/x/y"):
            with self.subTest(data=data), self.assertRaises(SandboxError):
                await self.transfer((), {"files_size": len(data)}, data)

    async def test_request_validation_and_output_budget_include_inputs(self):
        for path in ("input", "/input/x", "input/../a", "output/x/y", "output//x", "output/a\\b",
                     "output/%2F", "output/\u202e", "output/" + "é" * 128):
            with self.subTest(path=path), self.assertRaises(ValueError):
                files.request_parts((Entry(path, b"", 0),))
        item = Entry("output/a", b"x", 0)
        for tree in ((item, item), (item, Entry("output/a/b", b"", 0)), (Entry("input/x", b"", 1 << 63),)):
            with self.assertRaises(ValueError):
                files.request_parts(tree)
        data = b"".join(files.request_parts((item,)))

        async def receive_tree(previous):
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            return await files.read_output(reader.readexactly, len(data), previous)

        for limit in ("MAX_BYTES", "MAX_ENTRIES"):
            with patch.object(files, limit, 1):
                inputs = (Entry("input/file", b"x", 0),)
                with self.assertRaises(ValueError):
                    files.request_parts((*inputs, item))
                with self.assertRaises(ValueError):
                    await receive_tree(inputs)
                self.assertEqual(await receive_tree((item,)), (item,))

    def test_files_are_never_included_in_model_results(self):
        result = ProgramResult("ok", output=(Entry("output/private", b"secret", 0),))
        for tool in (RunPython, Bash):
            completed = tool(self.runner(), owner="owner").finish(result)
            self.assertEqual(completed.payload, {"stdout": "ok"} if tool is RunPython else
                             {"stdout": "ok", "stderr": "", "exit_code": 0})

    async def test_bash_sends_only_code_after_admission(self):
        async def respond(reader, writer):
            request = await receive(reader)
            self.assertEqual(request["profile"], "bash_python" if candidate and not public else "bash")
            self.assertEqual(request["fairness_key"], "owner")
            self.assertEqual(request["access"], "public" if public else "local")
            self.assertLessEqual(request["timeout_ms"], 2000)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(reader.read(1), .01)
            self.assertNotIn("program", request)
            self.assertEqual(request["storage"], "volatile-v2")
            writer.write(frame({"run_id": request["run_id"], "status": "admitted", "storage": "volatile-v2"}))
            await writer.drain()
            program = "echo café".encode()
            self.assertEqual(request["program_size"], len(program))
            self.assertEqual(await reader.readexactly(len(program)), program)
            writer.write(frame({"run_id": request["run_id"], **program_reply("part", "error", 41)}))
            await writer.drain()

        for public, candidate in ((False, False), (True, False), (False, True), (True, True)):
            async with self.listen(respond) as sandbox:
                if candidate:
                    sandbox._local_bash_profile = "bash_python"
                deadline = asyncio.get_running_loop().time() + 2
                result = await sandbox.run(deadline, code="echo café", profile="bash", fairness_key="owner", public=public)
                self.assertEqual(result, ProgramResult("part", "error", 41, output=()))

    async def test_admission_refusal_is_distinct_and_never_sends_code(self):
        for reason in ("queue_full", "queue_timeout", "restart", "invalid"):
            admitted = asyncio.Event()

            async def respond(reader, writer):
                request = await receive(reader)
                writer.write(frame({"run_id": request["run_id"], "status": "not_admitted", "reason": reason}))
                await writer.drain()
                self.assertEqual(await reader.read(), b"")

            with self.subTest(reason=reason):
                async with self.listen(respond) as sandbox:
                    with self.assertRaises(SandboxError) as error:
                        await sandbox.run(asyncio.get_running_loop().time() + 2, code=CODE,
                                          fairness_key="guest", on_admitted=admitted.set)
                    self.assertEqual(error.exception.reason, reason)
                    self.assertFalse(admitted.is_set())

    @patch("app.conversation.controller.SANDBOX_CHAT_JSON", True)
    @patch("app.conversation.controller.TOOL_HISTORY_MODE", "none")
    async def test_expiry_during_admission_sends_no_program_files_or_chat(self):
        access = TemporaryFiles({"input/test": Entry("input/test", b"private", 0)}, lambda: True)

        async def respond(reader, writer):
            request = await receive(reader)
            self.assertGreater(request["chat_size"], 0)
            self.assertGreater(request["files_size"], 0)
            self.assertTrue(access.lock.locked())
            access.owned = lambda: False
            writer.write(frame({"run_id": request["run_id"], "status": "admitted", "storage": "volatile-v2"}))
            await writer.drain()
            self.assertEqual(await reader.read(), b"")

        async def stream(messages, **kwargs):
            if messages[-1]["role"] == "user":
                yield CALL
            else:
                error = json.loads(messages[-1]["content"])["error"]
                self.assertEqual(error, "Sandbox Pool did not return a valid Python result.")
                yield "OK"

        async with self.listen(respond) as runner:
            handler = RunPython(runner, owner="guest", files=access)
            async for event in Conversation(records()).reply(SimpleNamespace(stream_reply=stream), "Run", handlers=[handler]):
                pass
        self.assertEqual(event["type"], "done")
        self.assertFalse(access.lock.locked())


    async def test_missing_or_incompatible_storage_never_receives_content(self):
        for profile in ("python", "bash"):
            for extra in ({}, {"storage": "disk"}, {"storage": "volatile-v1"},
                          {"storage": "volatile-v2", "run_id": "wrong"},
                          {"storage": "volatile-v2", "unverified": True}):
                admitted = Mock()

                async def respond(reader, writer):
                    request = await receive(reader)
                    self.assertEqual(request.keys(), {"run_id", "profile", "access", "fairness_key",
                                                     "storage", "program_size", "files_size", "chat_size", "timeout_ms"})
                    self.assertEqual(request["storage"], "volatile-v2")
                    self.assertNotIn("secret", json.dumps(request))
                    writer.write(frame({"run_id": request["run_id"], "status": "admitted", **extra}))
                    await writer.drain()
                    self.assertEqual(await reader.read(), b"")

                with self.subTest(profile=profile, extra=extra):
                    async with self.listen(respond) as sandbox:
                        deadline = asyncio.get_running_loop().time() + 2
                        with self.assertRaises(SandboxError):
                            await sandbox.run(deadline, profile=profile, code="secret", fairness_key="guest",
                                              files=(Entry("input/secret", b"secret bytes", 0),), chat_json=b"secret turn",
                                              on_admitted=admitted)
                    admitted.assert_not_called()

    async def test_duplicate_storage_in_admission_is_rejected(self):
        async def respond(reader, writer):
            request = await receive(reader)
            body = json.dumps({"run_id": request["run_id"], "status": "admitted", "storage": "disk"})
            body = (body[:-1] + ', "storage": "volatile-v2"}').encode()
            writer.write(LENGTH.pack(len(body)) + body)
            await writer.drain()
            self.assertEqual(await reader.read(), b"")

        async with self.listen(respond) as sandbox:
            with self.assertRaises(SandboxError):
                await sandbox.run(asyncio.get_running_loop().time() + 2, code=CODE, fairness_key="guest")

    async def test_wrong_service_uid_receives_no_job_header(self):
        async def respond(reader, writer):
            self.assertEqual(await reader.read(), b"")

        async with self.listen(respond, uid=os.geteuid() + 1) as sandbox:
            with patch.object(SandboxPool, "available", new_callable=PropertyMock, return_value=True):
                with self.assertRaisesRegex(SandboxError, "identity"):
                    await sandbox.run(asyncio.get_running_loop().time() + 1, code=CODE, fairness_key="guest")

    async def test_wire_failures_do_not_become_success_or_trigger_a_second_request(self):
        cases = [
            {"run_id": "wrong", **program_reply("OK")},
            {**program_reply("OK"), "exit_code": True},
            program_reply("x" * (16 * 1024 + 1)),
            {"status": "failed", "reason": "memory_limit", "stderr": "private path"},
        ]
        for reply in cases:
            async def respond(reader, writer):
                request = await receive(reader)
                run_id = request["run_id"]
                writer.write(frame({"run_id": run_id, "status": "admitted", "storage": "volatile-v2"}))
                await writer.drain()
                self.assertEqual(await reader.readexactly(request["program_size"]), CODE.encode())
                writer.write(frame({"run_id": run_id, **reply}))
                await writer.drain()
                self.assertEqual(await reader.read(), b"")

            with self.subTest(status=reply["status"]):
                async with self.listen(respond) as sandbox:
                    with self.assertRaisesRegex(SandboxError, "did not return a valid result|did not return a valid Python"):
                        await sandbox.run(asyncio.get_running_loop().time() + 1, code=CODE, fairness_key="guest")
