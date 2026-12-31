import asyncio
from datetime import datetime
import json
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx

from app.agent.history.render import turn_history
from app.agent.tool_loop import Conversation
from app.api.access import GUEST_COOKIE
from app.chats.files import UploadLimit
from app.chats.store import ChatStore
from app.config import LIMITS
from app.main import app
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

    @patch("app.agent.tool_loop.SANDBOX_CHAT_JSON", False)
    def test_timeout_before_first_word_saves_only_question_and_failed_round(self):
        self.set_settings(self.path, "none")

        async def stream(*args, **kwargs):
            raise TimeoutError
            yield

        with patch.object(app.state.llm_pool, "stream_reply", stream):
            terminal = self.send()
        [turn] = self.store.turns(self.owner, self.chat_id)
        self.assertEqual((turn.id, turn.status, turn.error_code), (terminal["turn_id"], "failed", "timeout"))
        self.assertEqual(turn.messages, [{"role": "user", "content": "Question"}])
        self.assertEqual(turn.rounds, [{"number": 1, "status": "timeout", "transcript": {"state": "server"}}])
        self.assertEqual(terminal["turn_status"], "failed")
        self.assertEqual(turn_history(turn, "full"), [])

    def test_read_timeout_with_text_can_be_continued_after_reopen(self):
        class Partial(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'event: response.output_text.delta\ndata: {"delta":"Part one."}\n'
                raise httpx.ReadTimeout("private connection detail")

        def pool(request):
            if request.url.path == "/v1/responses":
                return httpx.Response(200, stream=Partial())
            return self.pool(request)

        client = httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(pool))
        self.addCleanup(asyncio.run, client.aclose())
        with patch.object(app.state.llm_pool, "client", client):
            event = self.send()
        self.assertEqual((event["turn_status"], event["code"]), ("interrupted", "timeout"))
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        [saved] = self.client.post(self.status).json()["turns"]
        self.assertEqual((saved["status"], saved["error_code"]), ("interrupted", "timeout"))
        self.assertNotIn("private connection detail", repr([saved, event]))
        self.body.update(request_id=str(uuid4()), text="Continue.")
        self.replies.append(response("Part two."))
        self.assertEqual(self.send()["type"], "done")
        self.assertEqual(self.requests[-1]["messages"][:2], [
            {"role": "user", "content": "Question"},
            {"role": "assistant", "content": "Part one.\n\n[Reply interrupted]"},
        ])

    def test_pool_timeout_after_a_tool_keeps_its_result_in_full(self):
        for code in ("vllm_serve_timeout", "upstream_timeout", "http_504"):
            with self.subTest(code=code):
                self.body.update(request_id=str(uuid4()))
                responses = iter([
                    httpx.Response(200, text=response(tool_calls=[PYTHON])),
                    httpx.Response(504) if code == "http_504" else httpx.Response(
                        200, text=f'event: response.failed\ndata: {json.dumps({"error": {"code": code}})}\n',
                    ),
                ])

                def pool(request):
                    return next(responses) if request.url.path == "/v1/responses" else self.pool(request)

                client = httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(pool))
                self.addCleanup(asyncio.run, client.aclose())
                with patch.object(app.state.llm_pool, "client", client):
                    event = self.send()
                self.assertEqual((event["turn_status"], event["code"]), ("interrupted", "timeout"))
                turn = self.store.turns(self.owner, self.chat_id)[-1]
                self.assertEqual(turn_history(turn, "full")[2]["tool_call_id"], "p")
                self.assertEqual(turn.rounds[-1]["status"], "timeout")

    def test_voice_timeout_counts_only_acknowledged_speech(self):
        async def exercise(played):
            chat = Conversation(save_turn=lambda turn: self.store.save_turn(self.owner, self.chat_id, turn))

            async def stream(*args, **kwargs):
                yield "Heard. Unplayed."
                chat.playback.segments.extend([(1, "Heard."), (1, "Unplayed.")])
                chat.mark_played("voice", played)
                raise TimeoutError

            events = [event async for event in chat.reply(SimpleNamespace(stream_reply=stream), "Hi",
                                                           spoken=True, response_id="voice")]
            self.assertIsNone(chat.playback)
            [turn] = chat.turns
            expected = "interrupted" if played else "failed"
            self.assertEqual((turn.status, events[-1]["turn_status"]), (expected, expected))
            self.assertEqual(turn.assistant, "Heard." if played else "")
            self.assertEqual(bool(turn_history(turn, "full")), bool(played))

        for played in (0, 1):
            asyncio.run(exercise(played))

    def test_unstarted_tools_have_identical_live_and_saved_activity(self):
        missing = {**PYTHON, "function": {"name": "unavailable", "arguments": "private"}}
        malformed = {**PYTHON, "id": "bad", "function": {"name": "bash", "arguments": "private"}}
        for calls in ([missing], [PYTHON, PYTHON], [PYTHON, malformed]):
            self.body["request_id"] = str(uuid4())
            self.replies.append(response(tool_calls=calls))
            stream = self.client.post(self.path + "/messages", json=self.body)
            events = [json.loads(line) for line in stream.text.splitlines()]
            self.assertEqual(events[-1]["turn_status"], "interrupted" if malformed in calls else "failed")
            activity = [e for e in events if e["type"] == "tool_call"]
            self.assertEqual(len(activity), len(calls))
            expected = ["failed" if call["id"] == "bad" else "interrupted" for call in calls]
            self.assertEqual([row["status"] for row in activity], expected)
            self.assertNotIn("private", repr(activity))
            self.assertEqual(activity, self.client.get(self.path).json()["turns"][-1]["tool_activity"])
        self.runner.run.assert_not_awaited()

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
        self.assertEqual(record.rounds[0]["reasoning"]["head"], "private reasoning")
        self.assertNotIn("secret", repr(record))
        for mode in ("none", "minimal", "placeholder", "full"):
            self.assertEqual(turn_history(record, mode), [])
        self.assertIn("already complete", self.send()["message"])
        self.body["request_id"] = str(uuid4())
        self.replies.append(response("Done."))
        self.assertEqual(self.send()["type"], "done")
        self.assertEqual([m["role"] for m in self.requests[-1]["messages"]], ["system", "user"])
        self.runner.run.assert_awaited_once()

    def test_missing_id_is_sealed_before_a_late_post_finishes_validation(self):
        instance = re.search(r'data-instance="([^"]+)"', self.client.get("/").text).group(1)

        async def exercise():
            started, release = asyncio.Event(), asyncio.Event()

            async def validate(*args, **kwargs):
                started.set()
                await release.wait()
                return {}

            headers = dict(self.client.headers)
            with patch("app.api.replies.reply_controls", validate):
                async with httpx.AsyncClient(base_url=LOCAL, headers=headers,
                                             transport=httpx.ASGITransport(app=app)) as client:
                    post = asyncio.create_task(client.post(f"{self.path}/messages", json=self.body))
                    await asyncio.wait_for(started.wait(), 2)
                    result = await client.post(self.status, headers={"X-Chat-Instance": instance})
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

    def test_restart_during_tool_execution_leaves_an_unconfirmed_attempt(self):
        async def exercise():
            started = asyncio.Event()

            async def block(*args, **kwargs):
                started.set()
                await asyncio.Event().wait()

            self.runner.run.side_effect = block
            self.replies.append(response(tool_calls=[PYTHON]))
            async with httpx.AsyncClient(base_url=LOCAL, headers=dict(self.client.headers),
                                         transport=httpx.ASGITransport(app=app)) as client:
                post = asyncio.create_task(client.post(f"{self.path}/messages", json=self.body))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    # Simulate the old process exiting before it could settle its claim.
                    app.state.conversations.clear()
                    app.state.chat_store = ChatStore(self.store.path)
                    self.assertEqual((await client.post(self.status)).json()["state"], "unconfirmed")
                finally:
                    post.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await post

        asyncio.run(exercise())
        self.assertEqual(self.client.post(self.status).json(), {"state": "unconfirmed", "turns": []})
        self.assertIn("already complete", self.send()["message"])
        self.assertFalse(self.client.get(self.path).json()["turns"])
        self.runner.run.assert_awaited_once()

    def test_running_attempt_blocks_duplicate_until_the_same_reply_is_saved(self):
        async def exercise():
            started, release = asyncio.Event(), asyncio.Event()

            async def stream(*args, **kwargs):
                started.set()
                await release.wait()
                yield "Done."

            limits = LIMITS.model_copy(update={"reply_settle_s": 0.02})
            with patch.object(app.state.llm_pool, "stream_reply", stream), patch("app.api.replies.LIMITS", limits):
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
                self.assertLogs("app.api.replies", level="ERROR"):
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
                patch.object(self.store, "end_attempt", fail_first_update), self.assertLogs("app.api.replies", level="ERROR"):
            asyncio.run(exercise())
        self.assertEqual(self.client.post(self.status).json(), {"state": "unsaved", "files": "changed", "turns": []})
        self.assertIn("already complete", self.send()["message"])
        self.runner.run.assert_awaited_once()

    def test_unconfirmed_when_both_writes_fail(self):
        self.replies.append(response("Done."))
        with patch.object(self.store, "save_turn", side_effect=sqlite3.OperationalError("disk full")), \
                patch.object(self.store, "end_attempt", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs("app.api.replies", level="ERROR"):
            self.assertTrue(self.send()["unsaved"])
        self.assertEqual(self.client.post(self.status).json()["state"], "unconfirmed")
        self.assertIn("already complete", self.send()["message"])

    def test_unsaved_terminal_state_and_expiry(self):
        self.replies.append(response("Done."))
        with patch.object(self.store, "save_turn", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs("app.api.replies", level="ERROR"):
            terminal = self.send()
        self.assertTrue(terminal["unsaved"])
        self.assertEqual(terminal["files"], "unchanged")
        self.assertEqual(self.client.post(self.status).json(), {"state": "unsaved", "files": "unchanged", "turns": []})
        self.assertFalse(self.client.get(self.path).json()["turns"])
        self.assertIn("already complete", self.send()["message"])
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at=0")
        self.assertEqual(self.client.post(self.status).status_code, 404)

    def test_public_budget_includes_retained_reasoning_on_a_failed_reply(self):
        headers = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}
        self.replies.append(response(reasoning_text="é" * 600, finish_reason="length"))
        limits = LIMITS.model_copy(update={"public_guest_turn_bytes": 1100})
        with patch("app.chats.store.LIMITS", limits):
            failed = self.send(headers=headers)
        self.assertIn("storage is full", failed["message"])
        self.assertTrue(failed["unsaved"])
        self.assertEqual(self.client.post(self.status).json()["state"], "unsaved")
        self.assertEqual(self.store.turns(self.owner, self.chat_id), [])

    def test_stop_after_partial_text_freezes_the_reasoning_before_the_save(self):
        saved = []

        async def exercise():
            async def stream(*args, **kwargs):
                yield {"type": "reasoning_delta", "text": "é"}
                yield "Visible"
                yield "Never reached"

            chat = Conversation(save_turn=lambda turn: saved.append(json.loads(turn.to_json())))
            events = chat.reply(SimpleNamespace(stream_reply=stream), "Hi", controls={"thinking": "disabled"})
            async for event in events:
                if event["type"] == "delta":
                    await events.aclose()
                    break

        asyncio.run(exercise())
        [turn] = saved
        self.assertEqual(turn["status"], "interrupted")
        self.assertEqual(turn["thinking"], "disabled")
        self.assertEqual(turn["rounds"][0]["reasoning"], {"original_bytes": 2, "head": "é", "tail": ""})
        self.assertEqual(turn["messages"][-1]["content"], "Visible")

    def test_limit_applies_across_public_chats_and_includes_failed_requests(self):
        headers = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}
        self.body["text"] = "é" * 200
        self.replies.append('event: response.failed\ndata: {}\n')
        with patch("app.chats.store.LIMITS", LIMITS.model_copy(update={"public_guest_turn_bytes": 1100})):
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
        with patch("app.chats.files.ChatFiles.save", side_effect=UploadLimit()):
            self.assertIsNone(self.send()["files"])
        turns = self.store.turns(self.owner, self.chat_id)
        self.assertEqual(turns[-1].tool_outcomes[0]["files"], "discarded")
        self.assertEqual(turns[-1].messages[1]["tool_calls"], [PYTHON])

    def test_one_record_contains_the_complete_turn_even_in_none(self):
        self.set_settings(self.path, "none")
        self.replies.extend([response("Checking.", tool_calls=[PYTHON]), response("Done.")])
        terminal = self.send()
        with self.store._connect() as db:
            row = db.execute("SELECT * FROM turns").fetchone()
        self.assertEqual(set(row.keys()), {"chat_id", "request_id", "id", "record"})
        self.assertEqual((row["request_id"], row["id"]), (self.key, terminal["turn_id"]))
        record = json.loads(row["record"])
        self.assertEqual(set(record), {"created_at", "uploads", "model", "mode", "status", "messages", "rounds",
                                       "reasoning_truncated", "transcript_access"})
        self.assertIsNotNone(datetime.fromisoformat(record["created_at"]).utcoffset())
        self.assertIn(record["created_at"], self.requests[0]["messages"][0]["content"])
        self.assertEqual(record["uploads"], [])
        self.assertEqual(record["mode"], "none")
        self.assertEqual(record["messages"], [
            {"role": "user", "content": "Question"}, self.requests[-1]["messages"][2],
            {"role": "tool", "tool_call_id": "p", "content": json.dumps({"stdout": "2\n", "stderr": "", "exit_code": 0})},
            {"role": "assistant", "content": "Done."},
        ])
        self.assertEqual([step["assistant_message"] for step in record["rounds"]], [1, 3])
        [tool] = record["rounds"][0]["tools"]
        self.assertEqual((tool["call_id"], tool["outcome"], tool["files"]), ("p", "succeeded", "unchanged"))
        [turn] = ChatStore(self.store.path).turns(self.owner, self.chat_id)
        self.assertEqual(json.loads(turn.to_json()), record)
        self.assertNotIn("activity", repr(record))
        self.assertNotIn("status", tool)
        self.assertEqual([row["status"] for row in turn.tool_activity], ["completed"])
        self.assertEqual(turn_history(turn, "full"), record["messages"])
        self.assertEqual(turn_history(turn, "none")[1]["content"], "Checking.\n\nDone.")
        self.assertNotRegex(self.client.post(self.status).text, "stdout|print|tool_calls|arguments")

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
            self.assertEqual((turn.status, turn.assistant, turn.id), ("interrupted", "Heard.", events[-1]["turn_id"]))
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
