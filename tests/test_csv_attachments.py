import _csv
import asyncio
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
from fastapi import HTTPException, Request, Response
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.attachments.inspection import MAX_CSV_BYTES
from app.attachments.service import Attachments
from app.attachments.storage import AttachmentStorage
from app.conversation.store import ChatStore
from app.main import GUEST_COOKIE, app, upload_csv
from app.tools.contract import ToolError
from app.upstreams.llm_pool import LLMPool
from runner import csv_profile, fixture_ipc


LOCAL = "http://127.0.0.1:8016"
PUBLIC = "https://chat.example.test"
INPUT = b"one,two\nPRIVATE_CELL,2\n"


class CSVAttachmentTests(unittest.TestCase):
    def setUp(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "chats.sqlite3"
        self.store = ChatStore(database)
        storage = self.enterContext(AttachmentStorage(database).locked())
        self.attachments = Attachments(self.store, storage)
        self.requests = []
        self.replies = []
        self.runner = SimpleNamespace(refresh=AsyncMock(), inspect_csv=AsyncMock(side_effect=self.inspect))
        pool = LLMPool(httpx.AsyncClient(base_url="http://pool.test", transport=httpx.MockTransport(self.pool)), "local")
        self.addCleanup(asyncio.run, pool.client.aclose())
        self.enterContext(patch.dict(app.state._state, {
            "chat_store": self.store, "attachments": self.attachments, "conversations": {},
            "public_origin": PUBLIC, "python_runner": self.runner, "csv_enabled": True, "csv_upload_chat": None,
            "web_search": object(), "transcription": None, "llm_pool": pool,
        }))
        self.client = self.enterContext(closing(TestClient(
            app, base_url=LOCAL, headers={"Origin": LOCAL}, client=("127.0.0.1", 52000),
        )))

    def pool(self, request):
        self.requests.append(json.loads(request.content))
        return httpx.Response(200, text=self.replies.pop(0))

    async def inspect(self, deadline, source, size):
        self.assertEqual(source.read(), INPUT)
        self.assertEqual(size, len(INPUT))
        return "2 2\n"

    def chat(self, *, private=True):
        response = self.client.post("/api/conversations", json={"private": private})
        self.assertEqual(response.status_code, 201)
        self.client.headers["Cookie"] = f"{GUEST_COOKIE}={self.client.cookies[GUEST_COOKIE]}"
        return "/api/conversations/" + response.json()["id"]

    def upload(self, chat):
        response = self.client.post(f"{chat}/files", params={"name": "fixture.csv"}, content=INPUT)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def test_selected_file_is_reusable_and_only_counts_reach_the_pool(self):
        chat = self.chat()
        file_id = self.upload(chat)
        self.assertEqual(self.client.get(f"{chat}/files/{file_id}/download").content, INPUT)
        tool_call = {"id": "csv_1", "type": "function", "function": {"name": "inspect_csv", "arguments": "{}"}}
        completed = 'event: response.completed\ndata: {}\n'
        for _ in range(2):
            app.state.conversations.clear()
            self.replies += [f"event: response.completed\ndata: {json.dumps({'tool_calls': [tool_call]})}\n",
                             'event: response.output_text.delta\ndata: {"delta": "Two records."}\n' + completed]
            response = self.client.post(f"{chat}/messages?dev", json={"text": "Count records.", "file_ids": [file_id]})
            events = [json.loads(line) for line in response.text.splitlines()]
            self.assertIn({"type": "delta", "text": "Two records."}, events)
            self.assertNotIn("pool_trace", response.text)
            first, final = self.requests[-2:]
            self.assertEqual([tool["function"]["name"] for tool in first["tools"]], ["inspect_csv"])
            self.assertEqual(json.loads(final["messages"][-1]["content"]), {"records": 2, "columns": 2})
            for payload in (first, final):
                self.assertIs(payload["allow_remote"], False)
                for private_value in ("PRIVATE_CELL", "fixture.csv", file_id, "web_search", "run_python"):
                    self.assertNotIn(private_value, json.dumps(payload))
        saved = self.client.get(chat).json()
        self.assertEqual([turn["file_ids"] for turn in saved["turns"]], [[file_id], [file_id]])
        self.assertEqual([file["id"] for file in saved["files"]], [file_id])
        self.assertEqual(self.runner.inspect_csv.await_count, 3)

    def test_private_chat_rejects_public_access_other_chats_and_audio(self):
        chat = self.chat()
        file_id = self.upload(chat)
        other = self.chat()
        self.assertEqual(self.client.post(f"{other}/messages", json={"text": "Count.", "file_ids": [file_id]}).status_code, 404)
        self.assertEqual(self.client.post(f"{chat}/attachments?name=x.mp3", content=b"x").status_code, 403)
        self.assertEqual(self.client.post(f"{chat}/messages", json={"text": "Listen.", "attachment_id": file_id}).status_code, 403)
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(f"{chat}/voice"):
                self.fail("Private chats cannot start voice")
        cookie = self.client.headers["Cookie"]
        with closing(TestClient(app, base_url=PUBLIC, headers={"Origin": PUBLIC, "Cookie": cookie})) as exposed:
            self.assertEqual(exposed.post("/api/conversations", json={"private": True}).status_code, 403)
            self.assertEqual(exposed.get("/api/conversations").json(), [])
            for path in (chat, f"{chat}/files", f"{chat}/files/{file_id}/download"):
                self.assertEqual(exposed.get(path).status_code, 404)
        self.assertEqual(self.client.get(chat, headers={"X-Forwarded-Proto": "https"}).status_code, 404)
        self.assertEqual(self.requests, [])

    def test_upload_rejections_do_not_publish_or_leave_staging(self):
        chat = self.chat()
        url = f"{chat}/files"
        self.assertEqual(self.client.post(url, params={"name": "bad\u202e.csv"}, content=INPUT).status_code, 422)
        self.assertEqual(self.client.post(f"{url}?name=x.csv", content=iter([b"x" * MAX_CSV_BYTES, b"y"])).status_code, 413)
        self.runner.inspect_csv.assert_not_awaited()
        invalid = AsyncMock(return_value="invalid\n")
        unavailable = AsyncMock(side_effect=ToolError("Runner unavailable"))
        for inspect, status in ((invalid, 422), (unavailable, 503)):
            with patch.object(self.runner, "inspect_csv", inspect):
                self.assertEqual(self.client.post(f"{url}?name=x.csv", content=INPUT).status_code, status)
        self.assertEqual(self.store.file_ids(), set())
        self.assertEqual(list(self.attachments.storage.root.glob(".stage-*")), [])

    def test_disconnect_cancels_inspection_and_releases_upload_slot(self):
        chat = self.chat()
        chat_id = UUID(chat.rsplit("/", 1)[-1])

        async def run():
            started = asyncio.Event()
            closed = asyncio.Event()

            async def inspect(*args):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    closed.set()

            body = {"type": "http.request", "body": INPUT, "more_body": False}

            async def receive():
                if body:
                    message = dict(body)
                    body.clear()
                    return message
                await started.wait()
                return {"type": "http.disconnect"}

            scope = {"type": "http", "scheme": "http", "server": ("127.0.0.1", 8016),
                     "client": ("127.0.0.1", 52000), "path": chat + "/files", "app": app,
                     "headers": [(b"host", b"127.0.0.1:8016"), *(
                         (key.encode(), value.encode()) for key, value in self.client.headers.items()
                     )]}
            with patch.object(self.runner, "inspect_csv", side_effect=inspect), self.assertRaises(HTTPException) as error:
                await asyncio.wait_for(upload_csv(chat_id, Request(scope, receive), Response(), "x.csv"), timeout=1)
            self.assertEqual(error.exception.status_code, 499)
            self.assertTrue(closed.is_set())

        asyncio.run(run())
        self.assertEqual(self.store.file_ids(), set())
        self.assertEqual(list(self.attachments.storage.root.glob(".stage-*")), [])
        self.assertIsNone(app.state.csv_upload_chat)

    def test_expiry_skips_busy_chat_and_revokes_download_afterwards(self):
        chat = self.chat()
        chat_id = chat.rsplit("/", 1)[-1]
        file_id = self.upload(chat)
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        _, reader = self.attachments.open(owner, chat_id, UUID(file_id))
        with reader, self.store._connect() as db:
            db.execute("UPDATE chats SET updated_at = '2000-01-01' WHERE id = ?", (chat_id,))
            db.commit()
            self.attachments.expire({chat_id})
            self.assertEqual(self.store.file_ids(), {file_id})
            self.attachments.expire(set())
            self.assertEqual(self.store.file_ids(), set())
            self.assertEqual(self.client.get(f"{chat}/files/{file_id}/download").status_code, 404)
            self.assertEqual(reader.read(), INPUT)


class CSVProfileTests(unittest.TestCase):
    def test_wire_selects_fixed_code_with_own_size_limit(self):
        fields = {"op": "run", "profile": "csv-inspection", "size": 3}
        with patch.object(fixture_ipc, "_admission", return_value=("a" * 32, 1)):
            fields.update(run_id="a" * 32, admit_before_ns=1)
            with patch.object(fixture_ipc, "_read_request", return_value=fields):
                request = fixture_ipc.read_python_request(None, app_uid=1000)
                self.assertIsInstance(request, fixture_ipc.CsvRequest)
                self.assertEqual((request.code, request.size), (csv_profile.PROGRAM, 3))
            for override in ({"size": True}, {"size": csv_profile.MAX_BYTES + 1}, {"code": "print(2)"}):
                with patch.object(fixture_ipc, "_read_request", return_value=fields | override):
                    with self.assertRaises(ValueError):
                        fixture_ipc.read_python_request(None, app_uid=1000)

    def test_fixed_program_counts_quoted_fields_and_rejects_malformed_rows(self):
        self.addCleanup(_csv.field_size_limit, _csv.field_size_limit())
        for body, expected in (('a,b\n"quoted, field",2\n', "2 2\n"), ('a,b\n"bad', "invalid\n"),
                               ("a,b\none\n", "invalid\n"), ("", "invalid\n")):
            with self.subTest(body=body), redirect_stdout(StringIO()) as output:
                fixture = StringIO(body)
                namespace = {"open": lambda path, **options: fixture}
                exec(csv_profile.PROGRAM, namespace)
                self.assertEqual(output.getvalue(), expected)
