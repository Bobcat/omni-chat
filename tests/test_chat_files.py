import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from app import files, prompts
from app.conversation.controller import Conversation
from app.conversation.store import ChatStore
from app.conversation.tool_selection import select_reply_tools
from app.main import app
from app.tools.contract import ToolError
from app.upstreams.sandbox.client import ProgramResult, SandboxError
from app.upstreams.sandbox.files import Entry
from test_chat_tools import ChatFixture


PYTHON = {"id": "p", "type": "function", "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}}
BASH = {"id": "b", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 2"}'}}
OLD = (Entry("output/é + 1", None, 123), Entry("output/é + 1/binary", b"\x00\xffprivate", 123456789))
NEW = (Entry("output/renamed", b"new", 456), Entry("output/empty", None, 789))


class StoredChatTests(ChatFixture):
    def setUp(self):
        super().setUp()
        app.state.bash_enabled = True
        self.url = self.chat()
        self.path = self.store.path.parent / "files" / self.url.rsplit("/", 1)[1]

    def ask(self, *calls, url=None):
        self.offer_calls(*calls)
        stream = self.client.post((url or self.url) + "/messages", json={"text": "Calculate."})
        self.assertIn('"type": "done"', stream.text)
        return [json.loads(m["content"]) for m in self.requests[-1]["messages"][-len(calls):]]

    @patch("app.conversation.controller.TOOL_HISTORY_MODE", "none")
    def test_batch_exit_one_exception_restore_and_remote_model_switch(self):
        self.assertFalse(self.path.exists())
        self.runner.run.side_effect = [
            ProgramResult("different", exit_code=1, output=OLD),
            ProgramResult("", "SANDBOX_PYTHON_ERROR ValueError on line 3: stopped", 1, output=NEW),
            ProgramResult("empty", output=()),
            ProgramResult("again", output=()),
        ]
        bash, python = self.ask(BASH, PYTHON)
        self.assertEqual(bash, {"stdout": "different", "stderr": "", "exit_code": 1})
        self.assertEqual(python, {"error": "Python did not complete successfully.",
                                  "diagnostic": "ValueError on line 3: stopped"})
        self.assertEqual(self.runner.run.await_args_list[1].kwargs["files"], OLD)
        self.assertFalse((self.path / "output/é + 1").exists())
        self.assertEqual((self.path / "output/renamed").read_bytes(), b"new")
        self.assertTrue((self.path / "output/empty").is_dir())
        self.assertEqual((self.path / "output/empty").stat().st_mtime_ns, 789)
        self.assertTrue((self.path / "input").is_dir())
        for path in [self.path.parent, self.path, *self.path.rglob("*")]:
            self.assertFalse(path.stat().st_mode & 0o077)
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.runner.run.await_count, 2)
        self.assertEqual(self.client.put(self.url + "/model", json={"model": "remote"}).status_code, 204)
        self.ask(PYTHON)
        self.assertEqual(self.requests[-1]["model"], "remote")
        self.assertCountEqual(self.runner.run.await_args.kwargs["files"], NEW)
        self.assertEqual(list((self.path / "output").iterdir()), [])
        self.ask(BASH)
        self.assertEqual(self.runner.run.await_args.kwargs["files"], ())
        for request in self.requests:
            self.assertEqual(request["instructions"].count(prompts.CHAT_FILE_INSTRUCTIONS), 1)
            self.assertNotIn("attachment:/", request["instructions"])
            self.assertNotIn("binary", json.dumps(request))
        self.assertNotIn("binary", self.client.get(self.url).text)

    def test_failed_or_rejected_replacement_keeps_the_old_files_and_program_status(self):
        self.runner.run.return_value = ProgramResult("", output=OLD)
        self.ask(PYTHON)
        for result, reason in (
            (ProgramResult("kept", files_error="quota"), "quota"),
            (ProgramResult("partial", exit_code=None, stop_reason="output_limit"), "output_limit"),
            (ProgramResult("", exit_code=None, stop_reason="deadline"), "deadline"),
            (ProgramResult("", exit_code=None, stop_reason="cancelled"), "cancelled"),
            (ProgramResult("bad", output=(Entry("input/wrong", b"forbidden", 0),)), "invalid_tree"),
            (ProgramResult("bad", output=(Entry("output/../escape", b"forbidden", 0),)), "invalid_tree"),
        ):
            with self.subTest(reason=reason):
                self.runner.run.return_value = result
                [payload] = self.ask(PYTHON)
                self.assertEqual(payload["files"], "discarded: " + reason)
                self.assertEqual(self.runner.run.await_args.kwargs["files"], OLD)
                self.assertEqual((self.path / "output/é + 1/binary").read_bytes(), OLD[1].data)
        self.assertFalse((self.path / "escape").exists())
        self.assertFalse((self.path / "input/wrong").exists())
        self.runner.run.return_value = ProgramResult("", "SANDBOX_PYTHON_ERROR ValueError", 1, files_error="invalid_tree")
        [failure] = self.ask(PYTHON)
        self.assertEqual(failure["diagnostic"], "ValueError")
        self.assertEqual(failure["files"], "discarded: invalid_tree")
        self.runner.run.return_value = ProgramResult("changed", "warning", 1, output=NEW)
        with patch("app.files._write_tree", side_effect=OSError("private error")):
            [uncertain] = self.ask(BASH)
        self.assertEqual(uncertain, {"stdout": "changed", "stderr": "warning", "exit_code": 1, "files": "unknown"})
        self.assertEqual((self.path / "output/é + 1/binary").read_bytes(), OLD[1].data)

    def test_same_guest_chats_are_separate_and_deleting_one_keeps_the_other(self):
        self.runner.run.return_value = ProgramResult("", output=OLD)
        self.ask(BASH)
        other = self.chat()
        self.ask(PYTHON, url=other)
        self.assertEqual(self.runner.run.await_args.kwargs["files"], ())
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(self.path.exists())
        self.ask(BASH, url=other)
        self.assertEqual(self.runner.run.await_args.kwargs["files"], OLD)
        self.assertEqual(self.client.post(self.url + "/messages", json={"text": "old"}).status_code, 404)
        self.assertFalse(self.path.exists())

    def test_interrupted_deletion_retries_only_the_marked_directory_on_startup(self):
        self.runner.run.return_value = ProgramResult("", output=OLD)
        self.ask(BASH)
        unrelated = self.path.parent / str(uuid4())
        unrelated.mkdir()
        with patch("app.conversation.store.remove_chat_files", side_effect=OSError("busy")):
            self.assertEqual(self.client.delete(self.url).status_code, 503)
            with self.assertLogs("app.conversation.store", level="WARNING") as logs:
                pending = ChatStore(self.store.path)
            self.assertNotIn(self.path.name, str(logs.output))
            self.assertNotIn("busy", str(logs.output))
            with pending._connect() as db:
                self.assertEqual(db.execute("SELECT chat_id FROM pending_file_deletions").fetchone()[0], self.path.name)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertTrue(self.path.exists())
        store = ChatStore(self.store.path)
        self.assertFalse(self.path.exists())
        self.assertTrue(unrelated.is_dir())
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT * FROM pending_file_deletions").fetchall(), [])

    def test_active_chat_rejects_deletion_before_waiting_for_storage(self):
        app.state.conversations[UUID(self.path.name)].voice_connections = 1
        with patch.object(self.store, "files_for") as access:
            self.assertEqual(self.client.delete(self.url).status_code, 409)
        access.assert_not_called()

    def test_file_instructions_cover_name_and_path_limits(self):
        from app.upstreams.sandbox import files as wire
        for value in (*wire._FORBIDDEN, "255", str(wire.MAX_DEPTH), f"{wire.MAX_PATH:,}"):
            self.assertIn(value, prompts.CHAT_FILE_INSTRUCTIONS)


class StorageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = ChatStore(self.root / "chats.sqlite3")
        self.chat = str(uuid4())
        self.owner, _ = self.store.create_chat(None, self.chat, "example")
        self.access = self.store.files_for(self.owner, self.chat)
        self.directory = self.root / "files" / self.chat
        self.runner = SimpleNamespace(available=True, run=AsyncMock(return_value=ProgramResult("", output=OLD)))

    def call(self, *, bash=False):
        access = self.store.files_for(self.owner, self.chat)
        handlers = select_reply_tools(None, owner=self.owner, runner=self.runner, files=access, allow_bash=True)
        tool = handlers[1 if bash else 0]
        call = tool.prepare((BASH if bash else PYTHON)["function"]["arguments"])
        return call.run(asyncio.get_running_loop().time() + 10)

    async def test_untrusted_files_are_bounded_and_never_follow_links_or_open_pipes(self):
        await self.call()
        source = self.root / "other"
        source.write_bytes(b"outside")
        source.chmod(0o600)
        path = self.directory / "input/test"
        def shared_file():
            path.touch()
            path.chmod(0o644)

        for create in (lambda: path.symlink_to(source), lambda: path.symlink_to(source.parent),
                       lambda: path.hardlink_to(source), lambda: os.mkfifo(path, 0o600),
                       shared_file):
            create()
            with self.assertRaises(ToolError):
                await self.call()
            path.unlink()
        path.touch(mode=0o600)
        os.truncate(path, files.MAX_BYTES)
        with self.assertRaises(ToolError):
            await self.call()
        self.assertEqual(self.runner.run.await_count, 1)
        self.assertEqual(source.read_bytes(), b"outside")

    async def test_root_symlink_cannot_expose_another_directory(self):
        target = self.root / "unrelated"
        target.mkdir(mode=0o700)
        (self.root / "files").symlink_to(target)
        with self.assertRaises(ToolError):
            await self.call()
        self.assertEqual(list(target.iterdir()), [])
        self.runner.run.assert_not_awaited()

    async def test_inputs_survive_replacement_and_count_against_the_same_budget(self):
        await self.call()
        source = self.directory / "input/original"
        source.write_bytes(b"\xff")
        source.chmod(0o600)
        os.utime(source, ns=(0, 1234))
        self.runner.run.return_value = ProgramResult("", output=())
        await self.call()
        self.assertIn(Entry("input/original", b"\xff", 1234), self.runner.run.await_args.kwargs["files"])
        self.assertEqual(source.read_bytes(), b"\xff")
        with patch("app.upstreams.sandbox.files.MAX_BYTES", 1), self.assertRaises(ValueError):
            await self.access.save(await self.access.load(), NEW)

    async def test_missing_or_wrong_owner_and_expired_guest_are_denied(self):
        other, _ = self.store.create_guest()
        with self.assertRaises(PermissionError):
            await self.store.files_for(other, self.chat).load()
        self.assertFalse(self.directory.exists())
        await self.call()
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at = 0 WHERE id = ?", (self.owner,))
        with self.assertRaises(ToolError):
            await self.call()
        self.runner.run.assert_awaited_once()
        with self.assertRaises(PermissionError):
            await self.access.save(OLD, NEW)
        self.assertTrue((self.directory / "output/é + 1/binary").is_file())

    async def test_lost_ownership_at_admission_and_before_publication(self):
        for before_transfer in (True, False):
            async def run(*args, on_admitted, **kwargs):
                if not before_transfer:
                    on_admitted()
                with self.store._connect() as db:
                    db.execute("UPDATE guests SET expires_at = 0 WHERE id = ?", (self.owner,))
                if before_transfer:
                    on_admitted()
                    self.fail("admission should have failed")
                return ProgramResult("", output=NEW)

            self.runner.run.side_effect = run
            with self.subTest(before_transfer=before_transfer):
                if before_transfer:
                    with self.assertRaises(ToolError):
                        await self.call()
                else:
                    self.assertEqual((await self.call()).files_error, "unknown")
                self.assertEqual(list((self.directory / "output").iterdir()), [])
                with self.store._connect() as db:
                    db.execute("UPDATE guests SET expires_at = 4000000000 WHERE id = ?", (self.owner,))

    async def test_memory_kill_discards_output_without_losing_the_previous_tree(self):
        await self.call()

        async def fail(*args, on_admitted, **kwargs):
            on_admitted()
            raise SandboxError("Killed", reason="memory_limit")

        self.runner.run.side_effect = fail
        with self.assertRaises(ToolError) as error:
            await self.call()
        self.assertEqual(error.exception.files, "discarded: memory_limit")
        self.assertEqual(await self.access.load(), OLD)

    @patch("app.conversation.controller.TOOL_HISTORY_MODE", "full")
    async def test_stop_reports_unknown_only_after_the_save_has_started(self):
        async def stream_reply(messages, **kwargs):
            yield [PYTHON]

        for voice in (False, True):
            for saving in (False, True):
                started, release = threading.Event(), threading.Event()
                write = files._write_tree
                conversation = Conversation()
                handlers = select_reply_tools(None, owner=self.owner, runner=self.runner, files=self.access)

                async def run(*args, on_admitted, **kwargs):
                    on_admitted()
                    if not saving:
                        started.set()
                        await asyncio.Event().wait()
                    return ProgramResult("", output=NEW)

                def pause(*args):
                    started.set()
                    if not release.wait(5):
                        raise TimeoutError("test did not release save")
                    write(*args)

                async def consume():
                    async for _ in conversation.reply(SimpleNamespace(stream_reply=stream_reply), "Try.",
                                                       handlers=handlers, spoken=voice,
                                                       response_id="v" if voice else None):
                        pass

                self.runner.run.side_effect = run
                with self.subTest(voice=voice, saving=saving), patch("app.files._write_tree", pause):
                    task = asyncio.create_task(consume())
                    try:
                        self.assertTrue(await asyncio.to_thread(started.wait, 2))
                        task.cancel()
                        await asyncio.sleep(0)
                    finally:
                        release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    if voice:
                        conversation.finish_playback("v", interrupted=True)
                    if not saving:
                        self.assertEqual(conversation.turns, [])
                        self.assertEqual(await self.access.load(), ())
                        continue
                    turn, = conversation.turns
                    self.assertTrue(turn.interrupted)
                    self.assertEqual(turn.tool_outcomes, [{"name": "run_python", "outcome": "cancelled"}])
                    self.assertEqual(json.loads(turn.tool_rounds[0]["results"][0])["files"], "unknown")
                    self.assertCountEqual(await self.access.load(), NEW)
                    await self.access.save(NEW, ())

    async def test_cancelled_save_holds_the_same_lock_until_the_worker_finishes(self):
        started, finish = threading.Event(), threading.Event()
        write = files._write_tree

        def pause(*args):
            started.set()
            if not finish.wait(5):
                raise TimeoutError("test did not release save")
            write(*args)

        with patch("app.files._write_tree", pause):
            first = asyncio.create_task(self.call(bash=True))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                first.cancel()
                second = asyncio.create_task(self.call())
                await asyncio.sleep(.03)
                first.cancel()
                self.assertTrue(self.access.lock.locked())
                self.runner.run.assert_awaited_once()
                self.assertFalse(first.done())
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
            await second
        self.assertEqual(self.runner.run.await_args.kwargs["files"], OLD)
        self.assertFalse(self.access.lock.locked())

    async def test_one_busy_chat_does_not_block_another_chat_of_the_same_guest(self):
        other = str(uuid4())
        self.store.create_chat(self.owner, other, "example")
        access = self.store.files_for(self.owner, other)
        async with self.access.lock:
            handlers = select_reply_tools(None, owner=self.owner, runner=self.runner, files=access)
            call = handlers[0].prepare(PYTHON["function"]["arguments"])
            await call.run(asyncio.get_running_loop().time() + 2)
            self.assertEqual(await access.load(), OLD)
            self.assertFalse(self.directory.exists())

    async def test_interrupted_text_and_voice_do_not_undo_a_completed_save(self):
        async def stream_reply(messages, **kwargs):
            self.assertIn(prompts.CHAT_FILE_INSTRUCTIONS, kwargs["instructions"])
            if messages[-1]["role"] == "user":
                yield [PYTHON]
            else:
                yield "Done."

        for voice in (False, True):
            conversation = Conversation()
            handlers = select_reply_tools(None, owner=self.owner, runner=self.runner, files=self.access)
            reply = conversation.reply(SimpleNamespace(stream_reply=stream_reply), "Try.",
                                       handlers=handlers, spoken=voice, response_id="voice" if voice else None)
            async for event in reply:
                if event.get("status") == "completed":
                    break
            await reply.aclose()
            if voice:
                conversation.finish_playback("voice", interrupted=True)
            self.assertEqual(await self.access.load(), OLD)
            await self.access.save(OLD, ())

    async def test_failed_publication_restores_old_output(self):
        await self.call()
        rename = os.rename

        def fail_new(source, destination, **kwargs):
            if source == ".new":
                raise OSError("test publication failure")
            return rename(source, destination, **kwargs)

        with patch("app.files.os.rename", fail_new):
            with self.assertRaises(OSError):
                await self.access.save(OLD, NEW)
        self.assertEqual(await self.access.load(), OLD)
        self.assertEqual({p.name for p in self.directory.iterdir()}, {"input", "output"})

    async def test_later_access_recovers_an_interrupted_rename(self):
        await self.call()
        (self.directory / "output").rename(self.directory / ".previous")
        (self.directory / ".new").mkdir(mode=0o700)
        self.assertEqual(await self.access.load(), OLD)
        self.assertFalse((self.directory / ".new").exists())
        self.assertFalse((self.directory / ".previous").exists())

    async def test_deleted_chat_cannot_be_recreated_by_a_queued_call(self):
        await self.call()
        async with self.access.lock:
            pending = asyncio.create_task(self.call())
            await asyncio.sleep(0)
            self.assertTrue(self.store.delete_chat(self.owner, self.chat))
        with self.assertRaises(ToolError):
            await pending
        self.assertFalse(self.directory.exists())
        self.runner.run.assert_awaited_once()
