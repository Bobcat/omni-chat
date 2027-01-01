import asyncio
from contextlib import AsyncExitStack
import ctypes
import errno
import json
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from time import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx

from app.agent.history.render import turn_history
from app.agent.prompts import reply as prompts
from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.agent.tools.contract import ToolError
from app.api.access import GUEST_COOKIE
from app.api.files import DownloadResponse
from app.chats import files
from app.chats.store import GUEST_AGE_S, ChatStore
from app.config import LIMITS
from app.main import app, expire_saved_chats
from app.upstreams.sandbox.client import ProgramResult, SandboxError
from app.upstreams.sandbox.files import Entry
from test_chat_tools import ChatFixture, LOCAL, PUBLIC
from test_tool_history import call


PYTHON = {"id": "p", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}}
BASH = {"id": "b", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 2"}'}}
OLD = (Entry("output/é + 1", None, 123), Entry("output/é + 1/binary", b"\x00\xffprivate", 123456789))
NEW = (Entry("output/renamed", b"new", 456), Entry("output/empty", None, 789))


def crash_at_exchange(database, owner, chat, after):
    access = ChatStore(database).files_for(owner, chat)
    exchange = files._exchange

    def interrupt(fd):
        if after:
            exchange(fd)
        os._exit(73)

    with patch("app.chats.files._exchange", interrupt):
        access._save(access._load(), NEW)


class PublicFileTests(ChatFixture):
    def setUp(self):
        super().setUp()
        app.state.public_files = True
        self.client.headers.update({"Host": "chat.example.test", "Origin": PUBLIC, "X-Forwarded-Proto": "https"})
        self.url = self.chat()
        self.owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        self.chat_id = self.url.rsplit("/", 1)[1]
        self.directory = self.store.path.parent / "files" / self.chat_id

    def send(self, url, data):
        self.offer_calls(PYTHON)
        self.runner.run.return_value = ProgramResult("", output=(Entry("output/x", data, 0),))
        response = self.client.post(url + "/messages", json={"text": "test"})
        self.assertIn('"type": "done"', response.text)
        return response

    def test_exact_tunnel_local_models_and_separate_guests(self):
        self.assertIn('data-files="1"', self.client.get("/").text)
        self.assertEqual(self.client.get("/api/models").json()["models"], ["local"])
        for headers in ({"X-Forwarded-Proto": "http"}, {"Host": "other.test"}, {"X-Forwarded-Proto": "https,https"}):
            self.assertIn('data-files="0"', self.client.get("/", headers=headers).text)
            self.assertEqual(self.client.put(self.url + "/input/a", headers=headers, content=b"x").status_code, 403)
        self.assertEqual(self.client.put(self.url + "/model", json={"model": "remote"}).status_code, 409)
        self.assertEqual(self.client.post("/api/conversations", json={"model": "remote"}).status_code, 409)
        with patch.dict(app.state._state, {"new_chat_models": ["remote"]}):
            self.assertEqual(self.client.post("/api/conversations").status_code, 409)
            self.assertIsNone(self.client.get("/api/models").json()["default_model"])
        self.assertEqual(self.client.put(self.url + "/input/a", content=b"one").status_code, 200)
        self.send(self.url, b"private")
        call = self.runner.run.await_args.kwargs
        self.assertEqual((call["public"], call["fairness_key"]), (True, self.owner))
        self.assertEqual(call["files"][0].data, b"one")
        self.assertFalse(self.requests[0]["allow_remote"])
        self.assertEqual(self.client.get(self.url + "/files").json(), {
            "input": [{"path": "a", "size": 3}], "output": [{"path": "x", "size": 7}],
        })
        self.assertEqual(self.client.get(self.url + "/input/a").content, b"one")
        self.assertEqual(self.client.get(self.url + "/output/x").content, b"private")
        self.client.cookies.clear()
        del self.client.headers["cookie"]
        second = self.chat()
        self.assertEqual(self.client.get(self.url + "/files").status_code, 404)
        self.assertEqual(self.client.get(self.url + "/input/a").status_code, 404)
        self.assertEqual(self.client.get(self.url + "/output/x").status_code, 404)
        self.assertEqual(self.client.put(self.url + "/input/a", content=b"two").status_code, 404)
        self.assertEqual(self.client.post(self.url + "/messages", json={"text": "test"}).status_code, 404)
        self.send(second, b"other")
        call = self.runner.run.await_args.kwargs
        self.assertNotEqual(call["fairness_key"], self.owner)
        self.assertEqual(call["files"], ())
        self.assertEqual(self.client.get(second + "/output/x").content, b"other")
        self.assertEqual((self.directory / "output/x").read_bytes(), b"private")

    def test_quotas_count_both_trees_across_chats_restart_and_deletion(self):
        second = self.chat()
        limits = SimpleNamespace(public_guest_file_bytes=6, total_file_bytes=10, local_file_reserve_bytes=2)
        with patch.object(files, "LIMITS", limits):
            self.assertEqual(self.client.put(self.url + "/input/a", content=b"123").status_code, 200)
            self.send(second, b"456")
            self.assertEqual(self.store.quota.total, 6)
            self.assertEqual(self.client.put(second + "/input/b", content=b"x").status_code, 413)
            self.send(second, b"4567")
            self.assertIn("discarded: quota", self.requests[-1]["messages"][-1]["content"])
            self.assertEqual(self.client.get(second + "/output/x").content, b"456")
            self.assertEqual(self.client.put(self.url + "/input/a?replace=true", content=b"abc").status_code, 200)
            self.send(second, b"45")
            self.assertEqual(self.client.put(second + "/input/b", content=b"x").status_code, 200)
            reopened = app.state.chat_store = ChatStore(self.store.path)
            self.assertEqual(reopened.quota.total, 6)
            self.assertEqual(self.client.put(self.url + "/input/b", content=b"z").status_code, 413)
            self.assertEqual(self.client.delete(self.url).status_code, 204)
            self.assertEqual(reopened.quota.total, 3)
            self.client.cookies.clear()
            del self.client.headers["cookie"]
            third = self.chat()
            self.assertEqual(self.client.put(third + "/input/a", content=b"123456").status_code, 413)
            self.assertEqual(self.client.put(third + "/input/a", content=b"12345").status_code, 200)
            self.send(third, b"x")
            self.assertEqual(self.client.get(third + "/output/x").status_code, 404)
            self.assertIn("discarded: quota", self.requests[-1]["messages"][-1]["content"])
            self.assertEqual(reopened.quota.total, 8)
            self.client.headers.pop("Host")
            self.client.headers.pop("X-Forwarded-Proto")
            self.client.headers["Origin"] = LOCAL
            self.client.cookies.clear()
            del self.client.headers["cookie"]
            local = self.chat()
            self.assertEqual(self.client.put(local + "/input/a", content=b"ab").status_code, 200)
            self.assertEqual(reopened.quota.total, 10)
            self.assertEqual(self.client.put(local + "/input/b", content=b"x").status_code, 413)

    def test_slow_public_downloads_leave_one_place_for_local_use_and_release_slots(self):
        self.send(self.url, b"secret")
        url = self.url + "/output/x"
        public = {"Host": "chat.example.test", "X-Forwarded-Proto": "https"}

        async def exercise():
            arrived, release = asyncio.Queue(), asyncio.Event()

            async def slow(scope, receive, send):
                async def blocked(message):
                    if message["type"] == "http.response.start" and message["status"] == 200:
                        arrived.put_nowait(True)
                        await release.wait()
                    await send(message)
                await app(scope, receive, blocked)

            transport = httpx.ASGITransport(app=slow, client=("127.0.0.1", 52000))
            async with httpx.AsyncClient(base_url=LOCAL, transport=transport,
                                         headers={"Cookie": self.client.headers["Cookie"]}) as client:
                pending = []
                async with asyncio.timeout(5):
                    for _ in range(7):
                        pending.append(asyncio.create_task(client.get(url, headers=public)))
                        await arrived.get()
                    with patch.object(files.ChatFiles, "open_download") as opened:
                        denied = await client.get(url, headers=public)
                        self.assertEqual(denied.status_code, 503)
                        self.assertNotIn("set-cookie", denied.headers)
                        opened.assert_not_called()
                    pending.append(asyncio.create_task(client.get(url)))
                    await arrived.get()
                    self.assertEqual((await client.get(url)).status_code, 503)
                    release.set()
                    for reply in await asyncio.gather(*pending):
                        self.assertEqual(reply.content, b"secret")
                    self.assertEqual((await client.get(url, headers=public)).content, b"secret")

        asyncio.run(exercise())

    def test_only_successful_regular_actions_renew_the_guest_and_cookie(self):
        second = self.chat()
        with patch("app.chats.store.time", return_value=1000) as now:
            for action in (lambda: self.client.put(self.url + "/input/a", content=b"abc"),
                           lambda: self.send(second, b"result"), lambda: self.client.get(second + "/output/x")):
                now.return_value += 10
                response = action()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.store.remaining(self.owner), GUEST_AGE_S)
                for field in ("Secure", "HttpOnly", "SameSite=lax", f"Max-Age={GUEST_AGE_S}"):
                    self.assertIn(field, response.headers["set-cookie"])
            now.return_value += 120
            for response in (self.client.get(self.url), self.client.get("/api/conversations"),
                             self.client.get("/api/models"), self.client.post("/api/conversations"),
                             self.client.get(second + "/files"), self.client.get(second + "/output/missing"),
                             self.client.put(self.url + "/input/a", content=b"conflict"),
                             self.client.post(self.url + "/messages", json={"text": ""})):
                self.assertNotIn("set-cookie", response.headers)
            self.assertEqual(self.store.remaining(self.owner), GUEST_AGE_S - 120)

    def test_expiry_removes_only_one_guest_and_retries_failed_file_cleanup(self):
        second = self.chat()
        self.send(self.url, b"secret")
        self.client.put(second + "/input/a", content=b"more")
        self.client.cookies.clear()
        del self.client.headers["cookie"]
        other = self.chat()
        self.send(other, b"kept")
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at = 0 WHERE id = ?", (self.owner,))
        self.assertFalse(self.store.renew(self.owner))
        with patch("app.chats.store.remove_chat_files", side_effect=OSError), self.assertLogs("app.main"):
            asyncio.run(expire_saved_chats(app.state))
        self.assertEqual(self.store.list_chats(self.owner), [])
        self.assertEqual(set(app.state.conversations), {UUID(other.rsplit("/", 1)[1])})
        with self.store._connect() as db:
            for table, count in (("chats", 1), ("turns", 1), ("guests", 1), ("pending_file_deletions", 2)):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count)
        self.assertEqual(self.store.quota.total, 14)
        asyncio.run(expire_saved_chats(app.state))
        self.assertEqual(self.store.quota.total, 4)
        self.assertEqual(len(list(self.directory.parent.iterdir())), 1)
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.client.get(other + "/output/x").content, b"kept")

    @patch("app.agent.tool_loop.HISTORY_TOOLS", True)
    def test_each_guest_gets_only_their_own_files_after_reload(self):
        for i in range(2):
            if i:
                self.client.cookies.clear()
                del self.client.headers["cookie"]
            url = self.chat()
            self.set_settings(url, "none")
            upload = f"upload-{i}".encode()
            self.assertEqual(self.client.put(url + "/input/chat.json", content=upload).status_code, 200)
            self.offer_calls(PYTHON)
            self.runner.run.return_value = ProgramResult(f"private-{i}", output=())
            self.client.post(url + "/messages", json={"text": f"first-{i}"})
            app.state.conversations.clear()
            self.send(url, b"saved")
            args = self.runner.run.await_args.kwargs
            self.assertTrue(args["public"])
            self.assertEqual([(e.path, e.data) for e in args["files"]], [("input/chat.json", upload)])
            self.assertNotIn("chat_json", args)
            self.assertNotIn("private-", str(self.requests[-2]["messages"]))
            self.assertEqual(self.client.get(url + "/output/chat.json").status_code, 404)
            self.assertEqual(self.client.get(url + "/chat.json").status_code, 404)

            self.offer_calls(call("h", "read_history", from_turn=0, to_turn=0, scope="tools"))
            self.client.post(url + "/messages", json={"text": "Check first result"})
            saved = self.requests[-1]["messages"][-1]["content"]
            self.assertIn(f"private-{i}", saved)
            self.assertNotIn(f"private-{1-i}", saved)

    def test_retention_notice_uses_server_settings_before_models_load(self):
        with patch("app.main.LIMITS", LIMITS.model_copy(update={"guest_days": 1, "temporary_idle_s": 90})):
            html = self.client.get("/").text
        self.assertIn("After 1 day of inactivity", html)
        self.assertIn('id="privacy-idle">90 seconds', html)
        self.assertNotIn("no automatic deletion", html)


class StoredChatTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.url = self.chat()
        self.path = self.store.path.parent / "files" / self.url.rsplit("/", 1)[1]

    def ask(self, *calls, url=None):
        self.offer_calls(*calls)
        stream = self.client.post((url or self.url) + "/messages", json={"text": "Calculate."})
        self.assertIn('"type": "done"', stream.text)
        return [json.loads(m["content"]) for m in self.requests[-1]["messages"][-len(calls):]]

    def test_only_published_file_changes_reach_the_live_viewer(self):
        report = "output/rapport.pdf"
        old = (Entry(report, b"old", 1), Entry("output/empty", b"", 2))
        new = (Entry(report, b"new", 1), Entry("output/empty", b"", 3))
        self.runner.run.return_value = ProgramResult("", output=old)
        self.ask(PYTHON)
        started = time()
        opened = float(self.client.get(self.url + "/" + report).headers["X-File-Snapshot"])
        self.assertLessEqual(started, opened)
        self.runner.run.side_effect = [ProgramResult("", output=new, exit_code=1), ProgramResult("", output=())]
        self.offer_calls(BASH, PYTHON)
        stream = self.client.post(self.url + "/messages", json={"text": "Change the report."})
        events = [json.loads(line) for line in stream.iter_lines()]
        bash, python = [event for event in events if "file_changes" in event]
        self.assertEqual((bash["name"], bash["file_changes"]["paths"]), ("bash", {report: "updated"}))
        self.assertLess(opened, bash["file_changes"]["at"])
        self.assertLessEqual(bash["file_changes"]["at"], time())
        self.assertEqual((python["name"], python["file_changes"]["paths"]),
                         ("bash", {report: "removed", "output/empty": "removed"}))
        self.assertNotIn(report, json.dumps(self.requests))
        self.assertNotIn(report, self.client.get(self.url).text)
        turn = self.client.get(self.url + "/turns/" + str(events[-1]["turn_id"]))
        self.assertEqual(turn.status_code, 200)
        self.assertNotIn(report, turn.text)
        self.runner.run.side_effect = None
        for output in ((), (Entry("input/wrong", b"bad", 1),)):
            self.runner.run.return_value = ProgramResult("", output=output)
            self.offer_calls(PYTHON)
            stream = self.client.post(self.url + "/messages", json={"text": "No changes."})
            self.assertIn('"type": "done"', stream.text)
            self.assertNotIn("file_changes", stream.text)

    @patch("app.agent.tool_loop.TOOL_HISTORY_MODE", "none")
    def test_batch_exit_one_exception_restore_and_remote_model_switch(self):
        self.assertFalse(self.path.exists())
        self.runner.run.side_effect = [
            ProgramResult("different", exit_code=1, output=OLD),
            ProgramResult("", "ValueError: stopped", 1, output=NEW),
            ProgramResult("empty", output=()),
            ProgramResult("again", output=()),
        ]
        bash, python = self.ask(BASH, PYTHON)
        self.assertEqual(bash, {"stdout": "different", "stderr": "", "exit_code": 1, "code_calls_remaining": 6})
        self.assertEqual(python, {"stdout": "", "stderr": "ValueError: stopped", "exit_code": 1,
                                  "code_calls_remaining": 6})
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
            self.assertIn("[Download](<attachment:/output/filename>)", request["instructions"])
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
        self.runner.run.return_value = ProgramResult("", "ValueError", 1, files_error="invalid_tree")
        [failure] = self.ask(PYTHON)
        self.assertEqual(failure["stderr"], "ValueError")
        self.assertEqual(failure["files"], "discarded: invalid_tree")
        self.runner.run.return_value = ProgramResult("changed", "warning", 1, output=NEW)
        with patch("app.chats.files._write_tree", side_effect=OSError("private error")):
            [uncertain] = self.ask(BASH)
        self.assertEqual(uncertain, {"stdout": "changed", "stderr": "warning", "exit_code": 1,
                                     "files": "unknown", "code_calls_remaining": 7})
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
        with patch("app.chats.store.remove_chat_files", side_effect=OSError("busy")):
            self.assertEqual(self.client.delete(self.url).status_code, 503)
            with self.assertLogs("app.chats.store", level="WARNING") as logs:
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


class UploadTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.url = self.chat()
        self.directory = self.store.path.parent / "files" / self.url.rsplit("/", 1)[1]
        self.inputs = self.url + "/input/"

    def put(self, name, data, **kwargs):
        return self.client.put(self.inputs + quote(name, safe=""), content=data, **kwargs)

    @patch("app.agent.tool_loop.TOOL_HISTORY_MODE", "full")
    def test_notice_for_two_uploads_stays_in_the_loop_and_out_of_history(self):
        data = {"januari.csv": b"product,n\nA,20\n", "februari.csv": b"product,n\nA,22\n"}
        for name, body in data.items():
            self.assertEqual(self.put(name, body).json(), {"name": name})
        self.assertFalse(self.requests)
        self.assertEqual(self.client.get(self.url).json()["turns"], [])
        self.runner.run.return_value = ProgramResult("", output=(Entry("output/totalen.csv", b"A,42\n", 1),))
        self.offer_calls(PYTHON)
        url = self.url + "/messages"
        result = self.client.post(url, json={"text": "Add the totals.", "uploads": list(data)})
        self.assertIn('"type": "done"', result.text)
        self.assertEqual(len(self.requests), 2)
        for request in self.requests:
            self.assertIn("without pasting them into code", request["instructions"])
            messages = request["messages"]
            user = next(i for i, message in enumerate(messages) if message["role"] == "user")
            self.assertEqual(messages[user]["content"], "Add the totals.")
            notice = messages[user - 1]
            self.assertEqual(notice["role"], "system")
            self.assertTrue(notice["content"].endswith(
                "\n\nFiles uploaded with the current user message:\n- /input/januari.csv\n- /input/februari.csv"))
            self.assertEqual(json.dumps(request).count("Files uploaded with"), 1)
            self.assertNotIn("A,20", json.dumps(request))
        self.assertEqual(self.requests[0]["messages"][:2], self.requests[1]["messages"][:2])
        with self.store._connect() as db:
            record = json.loads(db.execute("SELECT record FROM turns").fetchone()[0])
        self.assertEqual(record["uploads"], list(data))
        self.assertIn(record["created_at"], notice["content"])
        self.assertNotIn("Files uploaded with", json.dumps(record))
        self.assertNotIn("A,20", json.dumps(record))
        actual = self.runner.run.await_args.kwargs["files"]
        self.assertEqual({e.path: e.data for e in actual}, {"input/" + name: body for name, body in data.items()})
        self.assertEqual(self.client.get(self.url + "/output/totalen.csv").content, b"A,42\n")
        app.state.conversations.clear()
        self.offer_calls(PYTHON)
        self.client.post(url, json={"text": "Again."})
        turns = self.client.get(self.url).json()["turns"]
        self.assertEqual([turn["uploads"] for turn in turns], [list(data), []])
        for request in self.requests[2:]:
            self.assertNotIn("Files uploaded with", json.dumps(request))
            self.assertNotIn("januari.csv", json.dumps(request))
        self.assertEqual(len(self.runner.run.await_args.kwargs["files"]), 3)

    def test_nfc_conflicts_need_confirmation_and_preserve_opaque_bytes(self):
        name = "café + A.bin"
        decomposed = "cafe\u0301 + A.bin"
        original = b"\xff\x00=2+2\r\n"
        self.assertEqual(self.put(decomposed, original).json(), {"name": name})
        path = self.directory / "input" / name
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.put(name, b"other").status_code, 409)
        self.assertEqual(path.read_bytes(), original)
        started = time()
        replaced = self.put(name, b"", params={"replace": "true"})
        self.assertEqual(replaced.status_code, 200)
        self.assertLessEqual(started, replaced.json()["file_changes"]["at"])
        self.assertEqual(replaced.json()["file_changes"]["paths"], {"input/" + name: "updated"})
        self.assertEqual(path.read_bytes(), b"")
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual({p.name for p in self.directory.iterdir()}, {"input", "output"})

    def test_rejected_upload_names_explain_what_to_change(self):
        for name, reason in (("Factuur #12.pdf", "Remove #"), ("50% korting.xlsx", "Remove %"),
                             ("data [v2].csv", "Remove [ ]"), ("é" * 128, "255 UTF-8 bytes")):
            response = self.put(name, b"")
            self.assertEqual(response.status_code, 422)
            self.assertIn(reason, response.json()["detail"])

    def test_only_owned_local_inputs_can_be_uploaded_or_named(self):
        _, token = self.store.create_guest()
        for headers, status in (({"Cookie": f"{GUEST_COOKIE}={token}"}, 404), ({"Origin": PUBLIC}, 403),
                                ({"X-Forwarded-For": "127.0.0.1"}, 403), ({"X-Temporary-Key": "x"}, 403)):
            self.assertEqual(self.put("file", b"private", headers=headers).status_code, status)
        public = self.client.put(PUBLIC + self.inputs + "file", content=b"private", headers={"Origin": PUBLIC})
        self.assertEqual(public.status_code, 403)
        with patch.object(app.state, "sandbox_pool", None):
            self.assertEqual(self.put("file", b"private").status_code, 403)
        for name in ("sub/path", "../outside", "bad\\file", "a#b", "a\nb", "%2e%2e", "é" * 128):
            with self.subTest(name=name):
                self.assertIn(self.put(name, b"private").status_code, (404, 422))
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.put("file", b"private").status_code, 200)
        for name in ("missing", "../output/x", "file\ninjected", "sub/file"):
            result = self.client.post(self.url + "/messages", json={"text": "Read.", "uploads": [name]})
            self.assertEqual(result.status_code, 422)
        body = {"text": "Read.", "uploads": ["file"]}
        self.assertEqual(self.client.post(self.url + "/messages", json=body, headers={"Via": "proxy"}).status_code, 403)
        self.assertEqual(self.client.post(self.chat() + "/messages", json=body).status_code, 422)
        self.directory.chmod(0o755)
        self.assertEqual(self.client.post(self.url + "/messages", json=body).status_code, 422)
        self.assertFalse(self.requests)

    def test_input_and_output_share_both_limits_including_replacements(self):
        with patch("app.chats.files.MAX_BYTES", 5), patch("app.chats.files.MAX_ENTRIES", 3):
            self.assertEqual(self.put("first", b"12345").status_code, 200)
            self.assertEqual(self.put("second", b"1").status_code, 413)
            self.assertEqual(self.put("first", b"12", params={"replace": "true"}).status_code, 200)
            self.runner.run.return_value = ProgramResult("", output=NEW)
            self.offer_calls(PYTHON)
            self.client.post(self.url + "/messages", json={"text": "Generate."})
            self.assertEqual(self.put("second", b"").status_code, 413)
            self.assertEqual(self.put("first", b"123", params={"replace": "true"}).status_code, 413)
            self.assertEqual((self.directory / "input/first").read_bytes(), b"12")
            self.assertEqual(self.put("first", b"ab", params={"replace": "true"}).status_code, 200)


class DownloadTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.chat_url = self.chat()
        chat_id = self.chat_url.rsplit("/", 1)[1]
        self.owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        self.access = self.store.files_for(self.owner, chat_id)
        self.directory = self.store.path.parent / "files" / chat_id
        self.url = self.chat_url + "/output/"

    def save(self, *entries):
        self.access._save(self.access._load(), entries)

    def test_listing_and_downloads_follow_current_tree(self):
        url = self.chat_url + "/files"
        empty = self.client.get(url)
        self.assertEqual(empty.json(), {"input": [], "output": []})
        self.assertFalse(self.directory.exists())
        self.assertNotIn("set-cookie", empty.headers)
        self.assertEqual(empty.headers["cache-control"], "no-store")
        upload = self.chat_url + "/input/chat.json"
        self.assertEqual(self.client.put(upload, content=b"original").status_code, 200)
        self.save(*OLD, Entry("output/chat.json", b"", 3))
        self.assertEqual(self.client.get(url).json(), {
            "input": [{"path": "chat.json", "size": 8}],
            "output": [{"path": "chat.json", "size": 0}, {"path": "é + 1/binary", "size": 9}],
        })
        response = self.client.get(upload)
        self.assertEqual(response.content, b"original")
        self.assertEqual(response.headers["content-disposition"], "attachment; filename*=UTF-8''chat.json")
        self.assertEqual(response.headers["content-type"], "application/octet-stream")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(self.client.get(self.url + "chat.json").content, b"")
        self.assertEqual(self.client.put(upload + "?replace=true", content=b"updated").status_code, 200)
        self.save()
        self.assertEqual(self.client.get(upload).content, b"updated")
        self.assertEqual(self.client.get(self.url + "chat.json").status_code, 404)
        self.assertEqual(self.client.get(url).json(), {"input": [{"path": "chat.json", "size": 7}], "output": []})

    def test_full_listing_never_loads_bytes(self):
        self.save(*(Entry(f"output/{i:03}", b"", 0) for i in reversed(range(files.MAX_ENTRIES))))
        os.truncate(self.directory / "output/000", files.MAX_BYTES)
        with patch("app.chats.files.os.fdopen", side_effect=AssertionError), patch("app.chats.files.os.read", side_effect=AssertionError):
            rows = self.client.get(self.chat_url + "/files").json()["output"]
        self.assertEqual(len(rows), files.MAX_ENTRIES)
        self.assertEqual(rows[0], {"path": "000", "size": files.MAX_BYTES})
        self.assertEqual(rows[-1], {"path": "255", "size": 0})

    def test_listing_and_input_access_wait_for_lock_and_recheck_expiry(self):
        upload = self.chat_url + "/input/a"
        self.client.put(upload, content=b"x")
        urls = (self.chat_url + "/files", upload)
        for url in urls:
            for headers in ({"Cookie": ""}, {"Origin": PUBLIC}, {"X-Temporary-Key": "abc"},
                            {"Sec-Fetch-Site": "cross-site"}, {"Via": "proxy"}):
                response = self.client.get(url, headers=headers)
                self.assertEqual(response.status_code, 404 if "Cookie" in headers else 403)
                self.assertEqual(response.headers["cache-control"], "no-store")
            with patch.object(app.state, "sandbox_pool", None):
                self.assertEqual(self.client.get(url).status_code, 403)

        async def exercise():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=LOCAL,
                                         headers=self.client.headers) as client:
                for expire in (False, True):
                    async with self.access.lock:
                        tasks = [asyncio.create_task(client.get(url)) for url in urls]
                        await asyncio.sleep(0)
                        self.assertTrue(all(not task.done() for task in tasks))
                        if expire:
                            with self.store._connect() as db:
                                db.execute("UPDATE guests SET expires_at=0")
                        else:
                            self.save(*NEW)
                    listing, download = await asyncio.gather(*tasks)
                    if expire:
                        self.assertEqual((listing.status_code, download.status_code), (404, 404))
                    else:
                        self.assertEqual(listing.json()["output"], [{"path": "renamed", "size": 3}])
                        self.assertEqual(download.content, b"x")

        asyncio.run(exercise())

    def test_input_rejects_links_and_unsafe_names(self):
        self.save(*NEW)
        (self.directory / "input/link").symlink_to(self.directory / "output/renamed")
        for path in ("link", "%2e%2e/output/renamed", "x%2flink", "x%252flink", "a%00b", "a%5Cb", "a" * 256):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(self.chat_url + "/input/" + path).status_code, 404)
        error = self.client.get(self.chat_url + "/files")
        self.assertEqual(error.status_code, 503)
        self.assertEqual(error.headers["cache-control"], "no-store")

    def test_download_after_reopening_without_tool_history(self):
        self.set_settings(self.chat_url, "none")
        name = "rapporten/café + Q&A (1).csv"
        data = b"product,total\r\nA,42\r\n"
        self.runner.run.return_value = ProgramResult("", output=(
            Entry("output/rapporten", None, 100), Entry("output/" + name, data, 200),
        ))
        self.offer_calls(PYTHON)
        self.replies[-1] = self.replies[-1].replace("Result.", "Done!")
        messages = self.chat_url + "/messages"
        self.assertIn("Done!", self.client.post(messages, json={"text": "Make a CSV."}).text)
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        saved = self.client.get(self.chat_url).json()["turns"]
        self.assertEqual(saved[0]["assistant"], "Done!")
        link = f"[Download](<attachment:/output/{name}>)"
        self.replies.append("event: response.output_text.delta\ndata: " + json.dumps({"delta": link}) +
                            "\nevent: response.completed\ndata: {}\n")
        self.assertIn('"type": "done"', self.client.post(messages, json={"text": "Give me the link."}).text)
        history = self.requests[-1]["messages"]
        self.assertFalse(any(m["role"] == "tool" or "tool_calls" in m for m in history))
        self.assertEqual(self.client.get(self.chat_url).json()["turns"][-1]["assistant"], link)
        self.client.headers.pop("Origin")
        response = self.client.get(self.url + quote(name), headers={"Range": "bytes=3-5", "If-Range": '"old"'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, data)
        self.assertEqual(response.headers["Content-Disposition"],
                         "attachment; filename*=UTF-8''caf%C3%A9%20%2B%20Q%26A%20%281%29.csv")
        self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
        self.assertEqual(response.headers["Content-Length"], str(len(data)))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Accept-Ranges"], "none")
        for header in ("Content-Range", "ETag", "Last-Modified"):
            self.assertNotIn(header, response.headers)
        self.runner.run.assert_awaited_once()

    def test_link_follows_current_path_and_never_creates_directories(self):
        url = self.url + "out"
        missing = self.client.get(url)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.headers["Cache-Control"], "no-store")
        self.assertFalse(self.directory.parent.exists())
        for data in (b"\x00\xff", b"AA", b"", b"<html>opaque</html>"):
            self.save(Entry("output/out", data, 1))
            self.assertEqual(self.client.get(url).content, data)
        self.save()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.save(Entry("output/out", b"gone", 1))
        self.assertEqual(self.client.delete(self.chat_url).status_code, 204)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertFalse(self.directory.exists())

    def test_only_the_owner_on_the_direct_local_listener_can_download(self):
        self.save(Entry("output/test", b"private", 1))
        url = self.url + "test"
        other, token = self.store.create_guest()
        self.assertNotEqual(other, self.owner)
        for cookie in ("", f"{GUEST_COOKIE}={token}"):
            self.assertEqual(self.client.get(url, headers={"Cookie": cookie}).status_code, 404)
        for headers in ({"X-Forwarded-For": "127.0.0.1"}, {"Via": "proxy"}, {"X-Temporary-Key": "abc"},
                        {"Origin": PUBLIC}, {"Sec-Fetch-Site": "cross-site"}, {"Host": "localhost:8016"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.get(url, headers=headers).status_code, 403)
        self.assertEqual(self.client.get(PUBLIC + url).status_code, 403)
        self.assertIn('data-files="0"', self.client.get(PUBLIC + "/").text)
        self.assertIn('data-files="1"', self.client.get("/").text)
        with patch.object(app.state, "sandbox_pool", None):
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertIn('data-files="0"', self.client.get("/").text)
        self.assertEqual(self.client.get(self.chat() + "/output/test").status_code, 404)
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at = 0 WHERE id = ?", (self.owner,))
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_download_rejects_unsafe_paths_links_devices_and_oversized_files(self):
        self.save(*OLD)
        output = self.directory / "output"
        private = self.directory / "input/original"
        private.touch(mode=0o600)
        private.write_bytes(b"private")
        (output / "link").symlink_to(private)
        (output / "folder").symlink_to(private.parent)
        (output / "hard").hardlink_to(private)
        os.mkfifo(output / "pipe", 0o600)
        (output / "large").touch(mode=0o600)
        os.truncate(output / "large", files.MAX_BYTES + 1)
        for path in ("", "é + 1", "é + 1%2Fbinary", "é + 1%252fbinary", "%2e%2e/input/original",
                     "%252e%252e/input/original", "%2Finput/original", "link", "folder/original", "hard",
                     "pipe", "large", "a%00b", "a%0db", "a%5Cb", "a" * 256):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(self.url + path).status_code, 404)
        self.assertEqual(self.client.get(self.url + quote("é + 1/binary")).content, OLD[1].data)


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
        tool, = select_reply_tools(None, owner=self.owner, runner=self.runner, files=access)
        call = tool.prepare((BASH if bash else PYTHON)["function"]["arguments"])
        return call.run()

    async def test_concurrent_public_upload_and_tool_cannot_both_claim_the_last_space(self):
        other = str(uuid4())
        self.store.create_chat(self.owner, other, "example")
        upload = self.store.files_for(self.owner, self.chat, public=True)
        tool = self.store.files_for(self.owner, other, public=True)

        async def chunks():
            yield b"abc"

        limits = SimpleNamespace(public_guest_file_bytes=3, total_file_bytes=10, local_file_reserve_bytes=2)
        with patch.object(files, "LIMITS", limits):
            async with tool.lock:
                previous = await tool.load()
                results = await asyncio.gather(upload.upload("a", chunks(), replace=False),
                                               tool.save(previous, NEW), return_exceptions=True)
            self.assertEqual(sum(isinstance(r, files.UploadLimit) for r in results), 1)
            self.assertEqual(self.store.quota.total, 3)
            self.assertEqual(ChatStore(self.store.path).quota.total, 3)
            # A local write can exceed the public guest quota, but still counts toward the server limit.
            await self.access.upload("local", chunks(), replace=False)
            self.assertEqual(self.store.quota.total, 6)
            limits.total_file_bytes = 6
            with self.assertRaises(files.UploadLimit):
                await self.access.upload("too-big", chunks(), replace=False)

    async def test_expiry_revokes_access_before_waiting_for_a_tool_to_release_its_lock(self):
        await self.call()
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at = 0")
        async with self.access.lock:
            state = SimpleNamespace(chat_store=self.store, conversations={UUID(self.chat): object()})
            sweep = asyncio.create_task(expire_saved_chats(state))
            async with asyncio.timeout(3):
                while state.conversations:
                    await asyncio.sleep(.01)
            self.assertFalse(sweep.done())
            self.assertTrue(self.directory.exists())
            with self.assertRaises(PermissionError):
                await self.access.save(OLD, NEW)
        await sweep
        self.assertFalse(self.directory.exists())
        self.assertEqual(self.store.quota.total, 0)

    async def test_fourth_public_upload_waits_without_holding_the_last_shared_slot(self):
        public = self.store.files_for(self.owner, self.chat, public=True)
        started, release = asyncio.Queue(), asyncio.Event()

        async def chunks(name):
            started.put_nowait(name)
            await release.wait()
            yield b"abc"

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            for name in ("a", "b", "c"):
                group.create_task(public.upload(name, chunks(name), replace=False))
                self.assertEqual(await started.get(), name)
            group.create_task(public.upload("d", chunks("d"), replace=False))
            group.create_task(self.access.upload("local", chunks("local"), replace=False))
            self.assertEqual(await started.get(), "local")
            release.set()
            self.assertEqual(await started.get(), "d")

    async def test_stage_upload_outside_tool_lock_and_check_conflicts_at_commit(self):
        received = asyncio.Event()

        async def chunks():
            yield b"old"
            received.set()

        async with self.access.lock:
            before = await self.access.load()
            task = asyncio.create_task(self.access.upload("one", chunks(), replace=False))
            await asyncio.wait_for(received.wait(), 2)
            self.assertFalse(task.done())
            self.assertEqual(await self.access.load(), before)
            await self.access.save(before, NEW)
        self.assertEqual(await task, "one")
        self.assertEqual((self.directory / "input/one").read_bytes(), b"old")
        self.assertIn(NEW[0], await self.access.load())
        results = await asyncio.gather(*(self.access.upload("race", chunks(), replace=False) for _ in range(2)),
                                       return_exceptions=True)
        self.assertEqual(results.count("race"), 1)
        self.assertEqual(sum(isinstance(r, FileExistsError) for r in results), 1)

    async def test_restart_removes_only_unfinished_uploads_from_the_chat_root(self):
        name = ".upload-" + uuid4().hex

        async def chunks():
            yield b"saved"

        await self.access.upload(name, chunks(), replace=False)
        (self.directory / name).write_bytes(b"unfinished")
        (self.directory / ".upload-other").touch()
        ChatStore(self.store.path)
        self.assertFalse((self.directory / name).exists())
        self.assertTrue((self.directory / ".upload-other").exists())
        self.assertEqual((self.directory / "input" / name).read_bytes(), b"saved")

    async def test_stream_overflow_cancellation_and_chat_deletion_remove_staging(self):
        async def oversized():
            yield b"12"
            yield b"34"
            self.fail("read beyond the first oversized chunk")

        with patch("app.chats.files.MAX_BYTES", 3), self.assertRaises(files.UploadLimit):
            await self.access.upload("big", oversized(), replace=False)
        self.assertEqual(list(self.directory.iterdir()), [])
        for delete in (False, True):
            started, release = asyncio.Event(), asyncio.Event()

            async def waiting():
                yield b"partial"
                started.set()
                await release.wait()

            task = asyncio.create_task(self.access.upload("file", waiting(), replace=False))
            await asyncio.wait_for(started.wait(), 2)
            if delete:
                async with self.access.lock:
                    self.assertTrue(self.store.delete_chat(self.owner, self.chat))
                release.set()
                with self.assertRaises(PermissionError):
                    await task
                self.assertFalse(self.directory.exists())
            else:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(list(self.directory.iterdir()), [])

    async def test_open_download_keeps_one_version_and_closes_on_disconnect(self):
        for disconnect in (False, True):
            original = b"a" * 150000
            await self.access.save(await self.access.load(), (Entry("output/file", original, 1),))
            source = self.access.open_download("output", "file")
            response = DownloadResponse(source, "file", AsyncExitStack())
            chunks = []

            async def send(message):
                if message["type"] == "http.response.body" and message["body"]:
                    chunks.append(message["body"])
                    if len(chunks) == 1:
                        await self.access.save(await self.access.load(), (Entry("output/file", b"b" * len(original), 1),))
                        if disconnect:
                            raise asyncio.CancelledError

            scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
            if disconnect:
                with self.assertRaises(asyncio.CancelledError):
                    await response(scope, AsyncMock(), send)
            else:
                await response(scope, AsyncMock(), send)
                self.assertGreater(len(chunks), 1)
                self.assertEqual(b"".join(chunks), original)
            self.assertTrue(source.closed)

    async def test_stalled_download_releases_deleted_file_and_slot_at_deadline(self):
        await self.access.save(await self.access.load(), NEW)
        resources = AsyncExitStack()
        await resources.enter_async_context(self.store.quota.downloads)
        source = self.access.open_download("output", "renamed")
        response = DownloadResponse(source, "renamed", resources)
        blocked = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body":
                self.assertTrue(self.store.delete_chat(self.owner, self.chat))
                self.assertEqual(os.fstat(source.fileno()).st_nlink, 0)
                blocked.set()
                await asyncio.Event().wait()

        with patch("app.api.files.LIMITS", SimpleNamespace(download_timeout_s=.15)):
            with self.assertRaises(TimeoutError):
                await response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), send)
        self.assertTrue(blocked.is_set())
        self.assertTrue(source.closed)
        async with asyncio.timeout(1), AsyncExitStack() as stack:
            for _ in range(8):
                await stack.enter_async_context(self.store.quota.downloads)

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

    @patch("app.agent.tool_loop.TOOL_HISTORY_MODE", "full")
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
                with self.subTest(voice=voice, saving=saving), patch("app.chats.files._write_tree", pause):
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
                    self.assertEqual(turn.status, "interrupted")
                    [tool] = turn.tool_outcomes
                    self.assertEqual((tool["call_id"], tool["outcome"], tool["files"]),
                                     (PYTHON["id"], "cancelled", "unknown"))
                    self.assertEqual(turn.messages[-1]["tool_calls"], [PYTHON])
                    self.assertNotIn("tool_calls", turn_history(turn, "full")[-1])
                    self.assertCountEqual(await self.access.load(), NEW)
                    await self.access.save(NEW, ())

    async def test_cancelled_listing_keeps_lock_until_worker_finishes(self):
        started, finish = threading.Event(), threading.Event()

        def pause():
            started.set()
            return finish.wait(5)

        with patch.object(self.access, "_list_files", pause):
            listing = asyncio.create_task(self.access.list_files())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                listing.cancel()
                await asyncio.sleep(0)
                self.assertTrue(self.access.lock.locked())
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await listing
        self.assertFalse(self.access.lock.locked())

    async def test_cancelled_save_holds_the_same_lock_until_the_worker_finishes(self):
        started, finish = threading.Event(), threading.Event()
        write = files._write_tree

        def pause(*args):
            started.set()
            if not finish.wait(5):
                raise TimeoutError("test did not release save")
            write(*args)

        with patch("app.chats.files._write_tree", pause):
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

    async def test_program_gets_its_full_deadline_after_the_chat_lock(self):
        limits = LIMITS.model_copy(update={"code_timeout_s": 0.2})
        with patch("app.agent.tools.bash.LIMITS", limits):
            async with self.access.lock:
                program = asyncio.create_task(self.call(bash=True))
                await asyncio.sleep(0.25)
                self.runner.run.assert_not_awaited()
                released = asyncio.get_running_loop().time()
            await program
        self.assertGreaterEqual(self.runner.run.await_args.args[0], released + limits.code_timeout_s)

    async def test_one_busy_chat_does_not_block_another_chat_of_the_same_guest(self):
        other = str(uuid4())
        self.store.create_chat(self.owner, other, "example")
        access = self.store.files_for(self.owner, other)
        async with self.access.lock:
            handlers = select_reply_tools(None, owner=self.owner, runner=self.runner, files=access)
            call = handlers[0].prepare(PYTHON["function"]["arguments"])
            await call.run()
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

    async def test_crash_either_side_of_exchange_keeps_one_complete_tree(self):
        await self.call()
        source = self.directory / "input/original"
        source.touch(mode=0o600)
        source.write_bytes(b"input")
        original = Entry("input/original", b"input", source.stat().st_mtime_ns)
        output = self.directory / "output"
        stage = self.directory / ".new"
        inode = output.stat().st_ino

        def contents(folder):
            return {Entry("output/" + str(path.relative_to(folder)),
                          None if path.is_dir() else path.read_bytes(), path.stat().st_mtime_ns)
                    for path in folder.rglob("*")}

        for after in (False, True):
            with self.subTest(after=after):
                child = multiprocessing.get_context("spawn").Process(
                    target=crash_at_exchange, args=(self.store.path, self.owner, self.chat, after))
                child.start()
                await asyncio.to_thread(child.join, 15)
                if child.is_alive():
                    child.kill()
                    child.join()
                self.assertEqual(child.exitcode, 73)
                self.assertEqual((stage if after else output).stat().st_ino, inode)
                self.assertEqual(contents(output), set(NEW if after else OLD))
                self.assertEqual(contents(stage), set(OLD if after else NEW))
                reopened = ChatStore(self.store.path)
                self.assertFalse(stage.exists())
                actual = await reopened.files_for(self.owner, self.chat).load()
                self.assertCountEqual(actual, (original,) + (NEW if after else OLD))

    async def test_syncs_final_contents_and_times_before_exchange_and_parent_before_cleanup(self):
        await self.access.load()
        sync, exchange, remove = os.fsync, files._exchange, files._remove
        events = []

        def record(fd):
            path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            events.append(path if path in (self.root, self.directory.parent) else str(path.relative_to(self.directory)))
            for entry in OLD:
                if path == self.directory / ".new" / entry.path.removeprefix("output/"):
                    self.assertEqual(path.stat().st_mtime_ns, entry.mtime_ns)
                    if entry.data is not None:
                        self.assertEqual(path.read_bytes(), entry.data)
            sync(fd)

        def swap(fd):
            events.append("exchange")
            exchange(fd)

        def cleanup(fd, name):
            events.append("cleanup")
            remove(fd, name)

        with (patch("app.chats.files.os.fsync", record), patch("app.chats.files._exchange", swap),
              patch("app.chats.files._remove", cleanup)):
            await self.access.save((), OLD)
        self.assertEqual(events, [
            ".", self.directory.parent, self.root, ".new/é + 1/binary", ".new/é + 1", ".new", ".",
            "exchange", ".", "cleanup", ".",
        ])

    async def test_failed_sync_or_unsupported_exchange_preserves_old_output(self):
        await self.call()
        sync = os.fsync
        for path in (self.root, self.directory / ".new/renamed", self.directory / ".new"):
            def fail_sync(fd):
                if Path(os.readlink(f"/proc/self/fd/{fd}")) == path:
                    raise OSError("disk full")
                sync(fd)

            with self.subTest(path=path), patch("app.chats.files.os.fsync", fail_sync), patch("app.chats.files._exchange") as swap:
                with self.assertRaises(OSError):
                    await self.access.save(OLD, NEW)
                swap.assert_not_called()
            self.assertEqual(await self.access.load(), OLD)

        def unsupported(*args):
            ctypes.set_errno(errno.EOPNOTSUPP)
            return -1

        with patch.object(files._LIBC, "renameat2", unsupported), patch("app.chats.files.os.rename") as rename:
            with self.assertRaises(OSError) as exc:
                await self.access.save(OLD, NEW)
            self.assertEqual(exc.exception.errno, errno.EOPNOTSUPP)
            rename.assert_not_called()
        self.assertEqual({p.name for p in self.directory.iterdir()}, {"input", "output"})
        self.assertEqual(await self.access.load(), OLD)

    async def test_ownership_lost_during_staging_prevents_exchange(self):
        await self.call()
        staged = self.directory / ".new/renamed"
        with patch.object(self.access, "owned", lambda: not staged.exists()), self.assertRaises(PermissionError):
            await self.access.save(OLD, NEW)
        self.assertFalse((self.directory / ".new").exists())
        self.assertEqual(await self.access.load(), OLD)

    async def test_failed_parent_sync_keeps_both_trees_until_recovery(self):
        await self.call()
        self.runner.run.return_value = ProgramResult("", output=NEW)
        sync = os.fsync
        old = self.directory / ".new/é + 1/binary"

        def fail_after_swap(fd):
            if old.exists():
                raise OSError("disk error")
            sync(fd)

        with patch("app.chats.files.os.fsync", fail_after_swap):
            self.assertEqual((await self.call()).files_error, "unknown")
            with self.assertRaises(OSError):
                await self.access.load()
        self.assertEqual(old.read_bytes(), OLD[1].data)
        self.assertEqual((self.directory / "output/renamed").read_bytes(), b"new")
        self.assertCountEqual(await self.access.load(), NEW)
        self.assertFalse((self.directory / ".new").exists())

    async def test_cleanup_failure_after_commit_does_not_change_success(self):
        await self.call()
        self.runner.run.return_value = ProgramResult("", output=NEW)
        with patch("app.chats.files._remove", side_effect=OSError("private")), self.assertLogs("app.chats.files") as logs:
            self.assertIsNone((await self.call()).files_error)
            ChatStore(self.store.path)
        self.assertNotIn("private", str(logs.output))
        self.assertNotIn(self.chat, str(logs.output))
        self.assertTrue((self.directory / ".new").is_dir())
        ChatStore(self.store.path)
        self.assertFalse((self.directory / ".new").exists())
        self.assertCountEqual(await self.access.load(), NEW)

    async def test_missing_output_blocks_cleanup_and_creation_of_an_empty_replacement(self):
        await self.call()
        output = self.directory / "output"
        stage = output.rename(self.directory / ".new")
        with self.assertLogs("app.chats.files"):
            ChatStore(self.store.path)
        with self.assertRaises(FileNotFoundError):
            await self.access.load()
        self.assertFalse(output.exists())
        self.assertEqual((stage / "é + 1/binary").read_bytes(), OLD[1].data)

    async def test_startup_only_cleans_known_chats_with_safe_directories(self):
        await self.call()
        stage = self.directory / ".new"
        stage.mkdir(mode=0o700)
        other = self.directory.parent / str(uuid4())
        other.mkdir(mode=0o700)
        (other / ".new").mkdir(mode=0o700)
        (other / "output").mkdir(mode=0o700)
        link = str(uuid4())
        self.store.create_chat(self.owner, link, "example")
        (self.directory.parent / link).symlink_to(other)
        with self.assertLogs("app.chats.files"):
            ChatStore(self.store.path)
        self.assertFalse(stage.exists())
        self.assertTrue((other / ".new").is_dir())
        stage.symlink_to(other)
        with self.assertLogs("app.chats.files"):
            ChatStore(self.store.path)
        self.assertTrue(stage.is_symlink())
        with self.assertRaises(OSError):
            await self.access.load()
        self.assertTrue((other / "output").is_dir())

    async def test_deletion_stays_pending_until_the_parent_sync_succeeds(self):
        await self.call()
        with patch("app.chats.files.os.fsync", side_effect=OSError("disk error")), self.assertRaises(OSError):
            self.store.delete_chat(self.owner, self.chat)
        self.assertFalse(self.directory.exists())
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT chat_id FROM pending_file_deletions").fetchone()[0], self.chat)
        reopened = ChatStore(self.store.path)
        with reopened._connect() as db:
            self.assertIsNone(db.execute("SELECT chat_id FROM pending_file_deletions").fetchone())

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
