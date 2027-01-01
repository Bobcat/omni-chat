import asyncio
import json
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx

from app.agent.tools.web_search import SearchResult, WebSearch
from app.api.access import GUEST_COOKIE
from app.chats.store import ChatStore
from app.chats.turns import ChatTurn
from app.config import LIMITS
from app.main import app
from app.upstreams.sandbox.client import ProgramResult
from app.upstreams.sandbox.files import Entry
from test_chat_tools import ChatFixture, LOCAL, PUBLIC
from test_tool_history import PYTHON, SEARCH, response


class DeleteTurnTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.path = self.chat()
        self.owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        self.chat_id = self.path.rsplit("/", 1)[1]
        self.conversation = app.state.conversations[UUID(self.chat_id)]

    def send(self, text="Question", **fields):
        result = self.client.post(self.path + "/messages", json={"text": text, **fields})
        return json.loads(result.text.splitlines()[-1])

    def turn_url(self, turn_id):
        return f"{self.path}/turns/{turn_id}"

    def test_deleted_text_is_cleared_from_sqlite_pages(self):
        for operation in ("turn", "chat", "expiry"):
            with self.subTest(operation=operation):
                chat_id = str(uuid4())
                owner, _ = self.store.create_chat(None, chat_id, "local")
                marker = str(uuid4())
                turn = ChatTurn([{"role": "user", "content": "Question"},
                                 {"role": "assistant", "content": marker * 600}], "local")
                self.store.save_turn(owner, chat_id, turn)
                self.assertGreater(self.store.path.read_bytes().count(marker.encode()), 0)
                if operation == "turn":
                    self.store.delete_last_turn(owner, chat_id, turn.id)
                elif operation == "chat":
                    self.store.delete_chat(owner, chat_id)
                else:
                    with self.store._connect() as db:
                        db.execute("UPDATE guests SET expires_at = 0 WHERE id = ?", (owner,))
                    self.store.expire_guests()
                self.assertEqual(self.store.path.read_bytes().count(marker.encode()), 0)

    @patch("app.agent.tool_loop.SANDBOX_CHAT_JSON", True)
    def test_delete_keeps_files_and_request_id_but_no_content_in_history_or_snapshot(self):
        self.set_settings(self.path, "full")
        upload = self.path + "/input/report.pdf"
        self.assertEqual(self.client.put(upload, content=b"original").status_code, 200)
        saved = (Entry("output/x", b"report", 1),)
        self.runner.run.return_value = ProgramResult("private result", output=saved)
        self.offer_calls(PYTHON)
        key = str(uuid4())
        body = {"request_id": key, "uploads": ["report.pdf"]}
        event = self.send("Read this.", **body)
        self.assertEqual(event["files"], "changed")
        status = f"{self.path}/replies/{key}/status"
        self.assertEqual(self.client.post(status).json()["turns"][0]["files"], "changed")
        url = self.turn_url(event["turn_id"])
        result = self.client.delete(url)
        self.assertEqual(result.json(), {"user": "Read this.", "uploads": ["report.pdf"]})
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(self.path + "/output/x").content, b"report")
        chat = self.client.get(self.path).json()
        self.assertEqual((chat["turns"], chat["title"], chat["model"]), ([], None, "local"))
        self.assertEqual(chat["settings"], {"tool_history_mode": "full", "transcript_access": True})
        self.assertEqual(self.client.post(status).json(), {"state": "deleted", "turns": []})
        self.assertEqual(self.send("Late", **body)["type"], "error")
        self.runner.run.assert_awaited_once()
        with self.store._connect() as db:
            row = db.execute("SELECT id, request_id, record FROM turns").fetchone()
            self.assertEqual(tuple(row), (event["turn_id"], key, b""))
        self.assertEqual(self.client.put(upload + "?replace=true", content=b"current").status_code, 200)
        self.offer_calls(PYTHON)
        fresh = self.send("Repeat.", request_id=str(uuid4()), uploads=["report.pdf"])
        self.assertGreater(fresh["turn_id"], event["turn_id"])
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.assertEqual(self.client.get(self.path).json()["title"], "Repeat.")
        call = self.runner.run.await_args.kwargs
        self.assertEqual({e.path: e.data for e in call["files"]}, {"input/report.pdf": b"current", "output/x": b"report"})
        self.assertIsNone(call["chat_json"])
        self.assertNotIn("private result", str(self.requests[-2]))
        self.assertIn("/input/report.pdf", str(self.requests[-2]))
        self.assertNotIn("Read this.", str(self.requests[-2]))
        self.assertEqual(self.client.post(self.path + "/messages", json={
            "text": "Repeat.", "uploads": ["missing.pdf"],
        }).status_code, 422)

    def test_delete_only_turn_keeps_a_custom_title(self):
        self.offer_calls(PYTHON)
        event = self.send("First question")
        self.assertEqual(self.client.put(self.path + "/title", json={"title": "Calculator"}).status_code, 204)
        self.assertEqual(self.client.delete(self.turn_url(event["turn_id"])).status_code, 200)
        self.assertEqual(self.client.get(self.path).json()["title"], "Calculator")

    def test_uncertain_publication_matches_on_completion_recovery_and_reopen(self):
        key = str(uuid4())
        self.offer_calls(PYTHON)
        self.runner.run.return_value = ProgramResult("ok", output=())
        with patch("app.chats.files.ChatFiles.save", side_effect=OSError):
            event = self.send(request_id=key)
        self.assertEqual((event["type"], event["files"]), ("done", "unknown"))
        [turn] = self.client.post(f"{self.path}/replies/{key}/status").json()["turns"]
        self.assertEqual(turn["files"], "unknown")
        self.assertEqual(self.client.get(self.path).json()["turns"], [turn])

    def test_reopen_delete_through_voice_and_failed_turns_and_count_reserved_ids(self):
        self.replies.extend([response("Voice."), 'event: response.failed\ndata: {}\n'])
        [voice] = self.voice_replies(self.path)
        failed = self.send(request_id=str(uuid4()))
        self.assertEqual(failed["turn_status"], "failed")
        first, last = self.turn_url(voice["turn_id"]), self.turn_url(failed["turn_id"])
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        self.assertEqual(self.client.delete(first).status_code, 409)
        self.assertEqual(self.client.delete(last).status_code, 200)
        [remaining] = self.client.get(self.path).json()["turns"]
        self.assertIsNone(remaining["request_id"])
        self.assertEqual(self.client.delete(first).status_code, 200)
        self.assertEqual(self.client.delete(first).status_code, 409)
        app.state.chat_store = ChatStore(self.store.path)
        self.assertEqual(self.client.get(self.path).json()["turns"], [])
        headers = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}
        with patch("app.chats.store.LIMITS", LIMITS.model_copy(update={"public_guest_turn_bytes": 383})):
            result = self.client.post(self.path + "/messages", headers=headers,
                                      json={"text": "Test", "request_id": str(uuid4())})
            self.assertIn("storage is full", result.text)
        self.replies.append(response("Done."))
        self.assertGreater(self.send("New title")["turn_id"], failed["turn_id"])
        self.assertEqual(self.client.get(self.path).json()["title"], "New title")
        self.assertEqual(self.client.delete(self.path).status_code, 204)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)

    def test_delete_interrupted_search_releases_source_numbers(self):
        search = app.state.web_search = WebSearch(None)
        search.search = AsyncMock(return_value=[SearchResult("A", "https://example.test/", "B")])
        self.offer_calls(SEARCH)
        self.send("Keep")
        self.replies.extend([response(tool_calls=[SEARCH]), 'event: response.failed\ndata: {"error":{"code":"upstream_timeout"}}\n'])
        event = self.send("Discard")
        self.assertEqual(event["turn_status"], "interrupted")
        self.assertEqual(self.conversation.next_source, 3)
        self.assertEqual(self.client.delete(self.turn_url(event["turn_id"])).status_code, 200)
        self.assertEqual(self.conversation.next_source, 2)
        self.offer_calls(SEARCH)
        self.send("Next")
        self.assertNotIn("Discard", str(self.requests[-1]))
        self.assertIn("Keep", str(self.requests[-1]))
        self.assertEqual(self.conversation.next_source, 3)

    def test_origin_temporary_key_other_owner_expiry_and_public_access(self):
        self.replies.append(response("First."))
        url = self.turn_url(self.send()["turn_id"])
        for headers, code in (({"Origin": "https://example.test"}, 403), ({"X-Temporary-Key": "x"}, 403),
                              ({"Cookie": f"{GUEST_COOKIE}={self.store.create_guest()[1]}"}, 404)):
            result = self.client.delete(url, headers=headers)
            self.assertEqual(result.status_code, code)
            self.assertIn("no-store", result.headers["cache-control"])
        self.assertEqual(self.client.delete(url, headers={
            "Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC,
        }).status_code, 200)
        self.replies.append(response("Second."))
        url = self.turn_url(self.send()["turn_id"])
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at=0")
        self.assertEqual(self.client.delete(url).status_code, 404)

    def test_busy_or_claimed_send_blocks_deletion(self):
        self.replies.append(response("First."))
        url = self.turn_url(self.send()["turn_id"])
        for key in ("voice_connections", "_reply_done", "playback"):
            with patch.object(self.conversation, key, 1):
                self.assertEqual(self.client.delete(url).status_code, 409)
        claim = str(uuid4())
        self.store.attempt(self.owner, self.chat_id, claim, public=False)
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.store.end_attempt(self.chat_id, claim, "stopped")
        self.assertEqual(self.client.delete(url).status_code, 200)

    def test_recheck_after_waiting_for_file_publication(self):
        self.replies.append(response("First."))
        url = self.turn_url(self.send()["turn_id"])

        async def exercise():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=LOCAL,
                                         headers=self.client.headers) as client:
                for expire in (False, True):
                    async with self.store.file_lock(self.chat_id):
                        task = asyncio.create_task(client.delete(url))
                        await asyncio.sleep(0)
                        self.assertFalse(task.done())
                        if expire:
                            with self.store._connect() as db:
                                db.execute("UPDATE guests SET expires_at=0")
                        else:
                            self.conversation.voice_connections = 1
                    self.assertEqual((await task).status_code, 404 if expire else 409)
                    self.conversation.voice_connections = 0

        asyncio.run(exercise())
        self.assertEqual(len(self.conversation.turns), 1)

    def test_send_waiting_for_model_validation_sees_updated_live_history(self):
        self.replies.extend([response("Old answer"), response("New answer")])
        url = self.turn_url(self.send("Remove me")["turn_id"])

        async def exercise():
            validating = asyncio.Event()
            proceed = asyncio.Event()

            async def controls(*args, **kwargs):
                validating.set()
                await proceed.wait()
                return {}

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=LOCAL,
                                         headers=self.client.headers) as client:
                with patch("app.api.replies.reply_controls", controls):
                    pending = asyncio.create_task(client.post(self.path + "/messages", json={
                        "text": "Next", "request_id": str(uuid4()),
                    }))
                    await asyncio.wait_for(validating.wait(), 2)
                    self.assertEqual((await client.delete(url)).status_code, 200)
                    proceed.set()
                    self.assertIn('"type": "done"', (await pending).text)

        asyncio.run(exercise())
        self.assertNotIn("Remove me", str(self.requests[-1]))
        self.assertNotIn("Old answer", str(self.requests[-1]))
        self.assertEqual([turn.user for turn in self.conversation.turns], ["Next"])
