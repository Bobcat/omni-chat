import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx

from app.config import LIMITS
from app.conversation.controller import Conversation
from app.conversation.store import ChatStore, lock_store
from app.conversation.upgrade import upgrade
from app.files import UploadLimit
from app.main import GUEST_COOKIE, INSTANCE_ID, app
from app.upstreams.llm.client import PoolError
from app.upstreams.sandbox.client import ProgramResult
from app.upstreams.sandbox.files import Entry
from test_chat_tools import ChatFixture, LOCAL, PUBLIC
from test_tool_history import MODE, PYTHON, response


class OrderedTurnTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.path = self.chat()
        self.owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        self.chat_id = self.path.rsplit("/", 1)[1]
        self.key = str(uuid4())
        self.body = {"text": "Question", "request_id": self.key}
        self.status = f"{self.path}/replies/{self.key}/status"

    def send(self, **kwargs):
        reply = self.client.post(f"{self.path}/messages", json=self.body, **kwargs)
        return [json.loads(line) for line in reply.text.splitlines()][-1]

    def test_timeout_before_first_word_saves_only_question_and_failed_round(self):
        async def stream(*args, **kwargs):
            raise TimeoutError
            yield

        with patch.object(app.state.llm_pool, "stream_reply", stream):
            terminal = self.send()
        [turn] = self.store.turns(self.owner, self.chat_id)
        self.assertEqual((turn.id, turn.status, turn.error_code), (terminal["turn_id"], "failed", "timeout"))
        self.assertEqual(turn.messages, [{"role": "user", "content": "Question"}])
        self.assertEqual(turn.rounds, [{"number": 1, "status": "failed"}])
        self.assertEqual(turn.history("full"), [])

    def test_partial_failure_survives_reload_but_only_retry_enters_history(self):
        self.replies.extend([
            response("Looking.", tool_calls=[PYTHON], reasoning_text="private reasoning"),
            'event: response.output_text.delta\ndata: {"delta":"Partial"}\n'
            'event: response.failed\ndata: {"error":{"code":"context_limit_exceeded","message":"secret"}}\n',
        ])
        with patch(MODE, "full"):
            failed = self.send()
        self.assertEqual(failed["code"], "context_limit_exceeded")
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        saved = self.client.post(self.status)
        self.assertIn("no-store", saved.headers["cache-control"])
        self.assertEqual(saved.json()["state"], "saved")
        [turn] = saved.json()["turns"]
        self.assertEqual(turn, self.client.get(self.path).json()["turns"][0])
        self.assertEqual(turn["id"], failed["turn_id"])
        self.assertEqual((turn["status"], turn["assistant"]), ("failed", "Looking.\n\nPartial"))
        self.assertNotRegex(saved.text, "private reasoning|secret|stdout|print")
        [record] = self.store.turns(self.owner, self.chat_id)
        self.assertEqual([m["role"] for m in record.messages], ["user", "assistant", "tool", "assistant"])
        self.assertEqual([r["status"] for r in record.rounds], ["completed", "failed"])
        self.assertNotRegex(repr(record), "private reasoning|secret")
        for mode in ("none", "minimal", "placeholder", "full"):
            self.assertEqual(record.history(mode), [])
        self.assertIn("already complete", self.send()["message"])
        self.body["request_id"] = str(uuid4())
        self.replies.append(response("Done."))
        self.assertEqual(self.send()["type"], "done")
        self.assertEqual([m["role"] for m in self.requests[-1]["messages"]], ["system", "user"])
        self.runner.run.assert_awaited_once()

    def test_missing_id_is_sealed_before_a_late_post_finishes_validation(self):
        async def exercise():
            started, release = asyncio.Event(), asyncio.Event()

            async def validate(*args, **kwargs):
                started.set()
                await release.wait()
                return {}

            headers = dict(self.client.headers)
            with patch("app.main.reply_controls", validate):
                async with httpx.AsyncClient(base_url=LOCAL, headers=headers,
                                             transport=httpx.ASGITransport(app=app)) as client:
                    post = asyncio.create_task(client.post(f"{self.path}/messages", json=self.body))
                    await asyncio.wait_for(started.wait(), 2)
                    result = await client.post(self.status, headers={"X-Chat-Instance": INSTANCE_ID})
                    release.set()
                    self.assertEqual(result.json()["state"], "unstarted")
                    self.assertIn("already complete", (await post).text)
        asyncio.run(exercise())
        self.assertFalse(self.requests)

    def test_unknown_and_abandoned_claims_never_start_again(self):
        self.assertEqual(self.client.post(self.status).json()["state"], "unconfirmed")
        self.assertIn("already complete", self.send()["message"])
        key = str(uuid4())
        self.body["request_id"] = key
        path = f"{self.path}/replies/{key}/status"
        self.store.attempt(self.owner, self.chat_id, key, public=False)
        self.assertEqual(self.client.post(path).json()["state"], "unconfirmed")
        self.assertIn("already complete", self.send()["message"])
        app.state.chat_store = ChatStore(self.store.path)
        self.assertEqual(self.client.post(path).json()["state"], "unconfirmed")
        self.assertIn("already complete", self.send()["message"])
        self.assertEqual(self.client.post(path, headers={"Origin": "https://other.invalid"}).status_code, 403)
        self.assertEqual(self.client.delete(self.path).status_code, 204)
        self.assertEqual(self.client.post(path).status_code, 404)
        with self.store._connect() as db:
            self.assertFalse(db.execute("SELECT * FROM attempts").fetchall())
        self.assertFalse(self.requests)

    def test_running_attempt_blocks_duplicate_until_the_same_reply_is_saved(self):
        async def exercise():
            started, release = asyncio.Event(), asyncio.Event()

            async def stream(*args, **kwargs):
                started.set()
                await release.wait()
                yield "Done."

            limits = LIMITS.model_copy(update={"reply_settle_s": 0.02})
            with patch.object(app.state.llm_pool, "stream_reply", stream), patch("app.main.LIMITS", limits):
                async with httpx.AsyncClient(base_url=LOCAL, headers=dict(self.client.headers),
                                             transport=httpx.ASGITransport(app=app)) as client:
                    post = asyncio.create_task(client.post(f"{self.path}/messages", json=self.body))
                    await asyncio.wait_for(started.wait(), 2)
                    try:
                        self.assertEqual((await client.post(self.status)).json()["state"], "running")
                        duplicate = await client.post(f"{self.path}/messages", json=self.body)
                        self.assertIn("already complete", duplicate.text)
                    finally:
                        release.set()
                    live = json.loads((await post).text.splitlines()[-1])
                    saved = (await client.post(self.status)).json()
                    self.assertEqual(saved["turns"][0]["id"], live["turn_id"])
        asyncio.run(exercise())

    def test_file_notice_survives_disconnect_when_answer_storage_fails(self):
        self.runner.run.return_value = ProgramResult("", output=(Entry("output/x", b"report", 1),))
        self.replies.extend([response(tool_calls=[PYTHON]), response("Done.")])
        with patch.object(self.store, "save_turn", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs("app.main", level="ERROR"):
            self.assertEqual(self.send()["files"], "changed")
        app.state.chat_store = ChatStore(self.store.path)
        self.assertEqual(self.client.post(self.status).json(), {"state": "unsaved", "files": "changed", "turns": []})

    def test_stop_retries_unsaved_status_after_two_failed_writes(self):
        self.runner.run.return_value = ProgramResult("", output=(Entry("output/x", b"report", 1),))
        end = self.store.end_attempt
        attempts = []

        def fail_first_update(*args):
            attempts.append(args)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("locked")
            end(*args)

        async def exercise():
            waiting = asyncio.Event()

            async def stream(messages, **kwargs):
                if messages[-1]["role"] == "user":
                    yield [PYTHON]
                    return
                waiting.set()
                await asyncio.Event().wait()

            async with httpx.AsyncClient(base_url=LOCAL, headers=dict(self.client.headers),
                                         transport=httpx.ASGITransport(app=app)) as client:
                with patch.object(app.state.llm_pool, "stream_reply", stream):
                    post = asyncio.create_task(client.post(f"{self.path}/messages", json=self.body))
                    try:
                        await asyncio.wait_for(waiting.wait(), 2)
                    finally:
                        post.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await post

        with patch.object(self.store, "save_turn", side_effect=sqlite3.OperationalError("locked")), \
                patch.object(self.store, "end_attempt", fail_first_update), self.assertLogs("app.main", level="ERROR"):
            asyncio.run(exercise())
        self.assertEqual(self.client.post(self.status).json(), {"state": "unsaved", "files": "changed", "turns": []})
        self.assertIn("already complete", self.send()["message"])
        self.runner.run.assert_awaited_once()

    def test_unconfirmed_when_both_writes_fail(self):
        self.replies.append(response("Done."))
        with patch.object(self.store, "save_turn", side_effect=sqlite3.OperationalError("disk full")), \
                patch.object(self.store, "end_attempt", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs("app.main", level="ERROR"):
            self.assertTrue(self.send()["unsaved"])
        self.assertEqual(self.client.post(self.status).json()["state"], "unconfirmed")
        self.assertIn("already complete", self.send()["message"])

    def test_unsaved_terminal_state_and_expiry(self):
        self.replies.append(response("Done."))
        with patch.object(self.store, "save_turn", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs("app.main", level="ERROR"):
            terminal = self.send()
        self.assertTrue(terminal["unsaved"])
        self.assertEqual(terminal["files"], "unchanged")
        self.assertEqual(self.client.post(self.status).json(), {"state": "unsaved", "files": "unchanged", "turns": []})
        self.assertFalse(self.client.get(self.path).json()["turns"])
        self.assertIn("already complete", self.send()["message"])
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at=0")
        self.assertEqual(self.client.post(self.status).status_code, 404)

    def test_limit_applies_across_public_chats_and_includes_failed_requests(self):
        headers = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}
        self.body["text"] = "é" * 250
        self.replies.append('event: response.failed\ndata: {}\n')
        with patch("app.conversation.store.LIMITS", LIMITS.model_copy(update={"public_guest_turn_bytes": 1100})):
            self.assertEqual(self.send(headers=headers)["type"], "error")
            self.assertEqual(self.client.post(self.status).json()["state"], "saved")
            other = self.chat()
            self.replies.append(response("No room."))
            events = self.client.post(other + "/messages", headers=headers, json=self.body).text
            self.assertIn("storage is full", events)
            self.assertFalse(self.client.get(other).json()["turns"])
            self.assertEqual(self.client.delete(self.path).status_code, 204)
            self.replies.append(response("Space again."))
            self.assertIn('"type": "done"', self.client.post(other + "/messages", headers=headers, json={
                **self.body, "request_id": str(uuid4()),
            }).text)

    @patch(MODE, "none")
    def test_file_notice_follows_publication_even_for_python_errors(self):
        saved = (Entry("output/x", b"report", 1),)
        for output, exit_code, expected in ((saved, 1, "changed"), ((Entry("output/x", b"report", 2),), 0, None),
                                            ((), 0, "changed")):
            self.body["request_id"] = str(uuid4())
            self.runner.run.return_value = ProgramResult("", exit_code=exit_code, output=output)
            self.replies.extend([response(tool_calls=[PYTHON]), 'event: response.failed\ndata: {}\n'])
            self.assertEqual(self.send()["files"], expected)
            self.assertEqual(self.client.get(self.path).json()["turns"][-1]["files"], expected)
        self.body["request_id"] = str(uuid4())
        self.runner.run.return_value = ProgramResult("", output=saved)
        self.replies.extend([response(tool_calls=[PYTHON]), 'event: response.failed\ndata: {}\n'])
        with patch("app.files.ChatFiles.save", side_effect=UploadLimit()):
            self.assertIsNone(self.send()["files"])
        turns = self.store.turns(self.owner, self.chat_id)
        self.assertEqual(turns[-1].tool_outcomes[0]["files"], "discarded")
        self.assertNotIn("tool_calls", repr(turns))

    def test_none_keeps_rounds_without_replaying_adjacent_messages(self):
        self.replies.extend([response("Checking.", tool_calls=[PYTHON]), response("Done.")])
        with patch(MODE, "none"):
            self.send()
        [turn] = ChatStore(self.store.path).turns(self.owner, self.chat_id)
        self.assertEqual(turn.mode, "none")
        self.assertEqual([msg["content"] for msg in turn.messages], ["Question", "Checking.", "Done."])
        self.assertEqual([step["message"] for step in turn.rounds], [1, 2])
        for mode in ("full", "placeholder"):
            self.assertEqual(turn.history(mode)[1:], [{"role": "assistant", "content": "Checking.\n\nDone."}])

    def test_playback_failure_uses_only_acknowledged_words_once(self):
        async def exercise():
            chat = Conversation(save_turn=lambda turn: self.store.save_turn(self.owner, self.chat_id, turn))

            async def stream(*args, **kwargs):
                yield "Heard. Not played."
                chat.playback.segments.extend([(1, "Heard."), (1, "Not played.")])
                chat.mark_played("voice", 1)
                raise PoolError("provider detail")

            events = [event async for event in chat.reply(SimpleNamespace(stream_reply=stream), "Hi",
                                                            spoken=True, response_id="voice")]
            self.assertEqual(events[-1]["text"], "Heard.")
            chat.mark_played("voice", 2)
            self.assertIsNone(chat.finish_playback("voice", interrupted=True))
            [turn] = self.store.turns(self.owner, self.chat_id)
            self.assertEqual((turn.status, turn.assistant, turn.id), ("failed", "Heard.", events[-1]["turn_id"]))
            self.assertNotIn("provider detail", repr(turn))

            def fail_save(turn):
                raise PoolError("Storage full.")

            chat.save_turn = fail_save
            events = [event async for event in chat.reply(SimpleNamespace(stream_reply=stream), "Hi",
                                                            spoken=True, response_id="voice")]
            self.assertTrue(events[-1]["unsaved"])
            self.assertEqual((events[-1]["response_id"], events[-1]["text"]), ("voice", "Heard."))
            self.assertIsNone(chat.playback)

        asyncio.run(exercise())

    def test_converter_reports_leftover_backup_after_commit(self):
        backup = self.store.path.with_name(self.store.path.name + ".before-transcript")
        backup.write_bytes(b"earlier database")
        with self.assertRaisesRegex(FileExistsError, "before-transcript"):
            upgrade(self.store.path)
        self.assertEqual(backup.read_bytes(), b"earlier database")

    def test_offline_conversion_rolls_back_and_preserves_partial_history(self):
        call = {"number": 1, "calls": [PYTHON], "text_length": 6, "separator_length": 2, "results": []}
        with self.store._connect() as db:
            db.executescript("""
                DROP TABLE turns;
                CREATE TABLE turns (
                    id INTEGER PRIMARY KEY, chat_id TEXT REFERENCES chats(id) ON DELETE CASCADE,
                    user_text TEXT, assistant_text TEXT, model TEXT, tool_activity TEXT, interrupted INTEGER,
                    tool_outcomes TEXT, tool_rounds TEXT
                );
            """)
            for key, batch in ((4, call), (5, {**call, "text_length": 500})):
                db.execute("INSERT INTO turns VALUES (?, ?, 'Question', ?, 'local', '[]', 1, ?, ?)",
                           (key, self.chat_id, "Check.\n\nPartial", '[{"name":"run_python","outcome":"succeeded"}]',
                            json.dumps([batch])))
        with lock_store(self.store.path), self.assertRaisesRegex(RuntimeError, "already owns"):
            upgrade(self.store.path)
        with self.assertRaisesRegex(ValueError, "boundary"):
            upgrade(self.store.path)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(assistant_text) FROM turns").fetchone()[0], 2)
            db.execute("UPDATE turns SET tool_rounds=? WHERE id=5", (json.dumps([{**call, "results": ["result"]}]),))
        upgrade(self.store.path)
        self.assertFalse(self.store.path.with_name("chats.sqlite3.before-transcript").exists())
        first, second = ChatStore(self.store.path).turns(self.owner, self.chat_id)
        self.assertEqual((first.id, second.id), (4, 5))
        self.assertIsNone(first.mode)
        for turn in (first, second):
            self.assertEqual(turn.history("full")[1]["content"], "Check.")
            self.assertEqual(turn.history("placeholder")[2]["content"], "[Tool succeeded. Result omitted.]")
            self.assertEqual(turn.history("full")[-1]["content"], "Partial\n\n[Reply interrupted]")
        self.assertEqual(first.history("full")[2]["content"], "[Tool succeeded. Result omitted.]")
        self.assertEqual(second.history("full")[2]["content"], "result")
