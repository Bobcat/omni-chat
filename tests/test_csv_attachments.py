import _csv
import ast
import asyncio
from contextlib import aclosing, closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import httpx
from fastapi import HTTPException, Request, Response
from fastapi.testclient import TestClient

from app import prompts
from app.attachments.inspection import MAX_CSV_BYTES
from app.attachments.service import Attachments
from app.attachments.storage import AttachmentStorage
from app.conversation.model import ChatTurn
from app.conversation.store import ChatStore
from app.main import GUEST_COOKIE, MessageRequest, app, expire_csv_periodically, send_message, upload_csv
from app.tools.contract import ToolError
from app.tools.create_csv import CreateCSV
from app.tools.web_search import SearchResult, WebSearch
from app.upstreams.llm.client import LLMPool
from app.upstreams.runner.client import PythonPreview, RunnerError
from runner import ipc
from runner.profiles import csv as csv_profile


LOCAL = "http://127.0.0.1:8016"
VOICE = "ws://127.0.0.1:8016"
PUBLIC = "https://chat.example.test"
INPUT = b"one,two\nPRIVATE_CELL,2\n"
OUTPUT_ROWS = [["name", "amount"], ["paper, blue", "-2"]]
OUTPUT = b'name,amount\r\n"paper, blue",-2\r\n'


def csv_call(call_id="csv-output", filename="report.csv"):
    return {"id": call_id, "type": "function", "function": {"name": "create_csv", "arguments": json.dumps({
        "filename": filename, "rows": OUTPUT_ROWS,
    })}}


class CSVAttachmentTests(unittest.TestCase):
    def setUp(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "chats.sqlite3"
        self.store = ChatStore(database)
        storage = self.enterContext(AttachmentStorage(database).locked())
        self.attachments = Attachments(self.store, storage)
        self.requests = []
        self.replies = []
        self.runner = SimpleNamespace(available=True, inspect_csv=AsyncMock(side_effect=self.inspect),
                                      run=AsyncMock(return_value=OUTPUT.decode()))
        pool = LLMPool(httpx.AsyncClient(base_url="http://pool.test", transport=httpx.MockTransport(self.pool)),
                       "local", remote_chat_models=["remote"])
        self.addCleanup(asyncio.run, pool.client.aclose())
        self.enterContext(patch.dict(app.state._state, {
            "chat_store": self.store, "attachments": self.attachments, "conversations": {},
            "public_origin": PUBLIC, "python_runner": self.runner, "csv_enabled": True, "python_csv": True,
            "web_search": None, "transcription": None, "llm_pool": pool,
        }))
        self.client = self.enterContext(closing(TestClient(
            app, base_url=LOCAL, headers={"Origin": LOCAL}, client=("127.0.0.1", 52000),
        )))

    def pool(self, request):
        if request.url.path == "/v1/admin/models":
            local = {
                "name": "local", "is_loaded": True, "resolved_backend": "vllm_serve",
                "capabilities": {
                    "modalities": ["text"], "multi_turn": True, "tool_calling": True,
                    "thinking_modes": ["default"], "reasoning_efforts": [], "ordered_system_messages": True,
                },
            }
            remote = {**local, "name": "remote", "resolved_backend": "openai_remote"}
            return httpx.Response(200, json={"models": [local, remote]})
        self.requests.append(json.loads(request.content))
        return httpx.Response(200, text=self.replies.pop(0))

    async def inspect(self, deadline, source, size):
        self.assertEqual(source.read(), INPUT)
        self.assertEqual(size, len(INPUT))
        return "2 2\n"

    def chat(self):
        response = self.client.post("/api/conversations")
        self.assertEqual(response.status_code, 201)
        self.client.headers["Cookie"] = f"{GUEST_COOKIE}={self.client.cookies[GUEST_COOKIE]}"
        return "/api/conversations/" + response.json()["id"]

    def upload(self, chat):
        response = self.client.post(f"{chat}/files", params={"name": "fixture.csv"}, content=INPUT)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def test_follow_up_offers_csv_creation_with_input_disabled(self):
        chat = self.chat()
        self.upload(chat)
        app.state.conversations.clear()
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "Yes."}\n'
                            'event: response.completed\ndata: {}\n')
        with patch.dict(app.state._state, {"python_csv": False}):
            response = self.client.post(f"{chat}/messages", json={"text": "Can you answer a follow-up?"})
        self.assertIn('"text": "Yes."', response.text)
        self.assertNotIn("pool_trace", response.text)
        [payload] = self.requests
        self.assertIs(payload["allow_remote"], False)
        self.assertEqual([tool["function"]["name"] for tool in payload["tools"]], ["run_python", "create_csv"])
        self.runner.run.assert_not_awaited()
        [turn] = self.client.get(chat).json()["turns"]
        self.assertEqual(turn["assistant"], "Yes.")

    def test_python_can_read_one_current_chat_csv_on_a_follow_up(self):
        chat = self.chat()
        file_id = self.upload(chat)
        self.assertEqual(self.client.get(f"{chat}/files/{file_id}/download").content, INPUT)
        sources = []
        code = "import _csv\nprint(list(_csv.reader(open('/input.csv')))[1][0])"

        async def run(deadline, *, code, csv_input, name):
            source, size = csv_input
            self.assertEqual(size, len(INPUT))
            self.assertEqual(source.read(), INPUT)
            sources.append(source)
            return "PRIVATE_CELL\n"

        self.runner.run.side_effect = run
        for selected in ([file_id], []):
            app.state.conversations.clear()
            tool_call = {"id": "py_1", "type": "function", "function": {"name": "run_python",
                         "arguments": json.dumps({"code": code})}}
            self.replies += [f"event: response.completed\ndata: {json.dumps({'tool_calls': [tool_call]})}\n",
                             'event: response.output_text.delta\ndata: {"delta": "I read the requested cell."}\n'
                             'event: response.completed\ndata: {}\n']
            expected_responses = [reply.splitlines() for reply in self.replies]
            response = self.client.post(f"{chat}/messages?dev", json={"text": "Read a cell.", "file_ids": selected})
            self.assertIn('"text": "I read the requested cell."', response.text)
            first, final = self.requests[-2:]
            events = list(map(json.loads, response.text.splitlines()))
            self.assertEqual(events[0], {"type": "csv_files"})
            [trace] = [event for event in events if event["type"] == "pool_trace"]
            self.assertEqual([json.loads(exchange["request"]) for exchange in trace["exchanges"]], [first, final])
            self.assertEqual([exchange["response_lines"] for exchange in trace["exchanges"]], expected_responses)
            self.assertEqual(response.headers["Cache-Control"], "no-store, no-transform")
            self.assertEqual([tool["function"]["name"] for tool in first["tools"]], ["run_python", "create_csv"])
            self.assertEqual(first["tools"], final["tools"])
            self.assertIn(prompts.DEFAULT_CSV_ATTACHMENT, first["messages"][-2]["content"])
            self.assertEqual(first["messages"][-1], {"role": "user", "content": "Read a cell."})
            self.assertEqual(json.loads(final["messages"][-1]["content"]), {"stdout": "PRIVATE_CELL\n"})
            self.assertNotIn("PRIVATE_CELL", json.dumps(first))
            self.assertNotIn(file_id, json.dumps(first))
            self.assertIs(first["allow_remote"], False)
            self.assertIs(final["allow_remote"], False)
        self.assertEqual(self.runner.run.await_count, 2)
        self.assertEqual(self.runner.inspect_csv.await_count, 1)
        self.assertTrue(all(source.closed for source in sources))
        saved = self.client.get(chat).json()
        self.assertNotIn("pool_trace", json.dumps(saved))
        self.assertEqual([turn["file_ids"] for turn in saved["turns"]], [[file_id], [file_id]])
        self.assertEqual([file["id"] for file in saved["files"]], [file_id])

    def test_bash_and_python_share_the_runner_and_stay_local(self):
        chat = self.chat()
        file_id = self.upload(chat)
        command = "head -n 1 /input.csv"
        calls = [
            {"id": "shell", "type": "function", "function": {"name": "bash",
             "arguments": json.dumps({"command": command})}},
            {"id": "python", "type": "function", "function": {"name": "run_python",
             "arguments": json.dumps({"code": "print(2)"})}},
        ]
        answer = ('event: response.output_text.delta\ndata: {"delta": "Result."}\n'
                  'event: response.completed\ndata: {}\n')
        with patch.dict(app.state._state, {"bash_enabled": True}):
            self.replies.extend([f"event: response.completed\ndata: {json.dumps({'tool_calls': calls})}\n", answer])
            response = self.client.post(f"{chat}/messages", json={"text": "Read the CSV."})
            expected_tools = ["run_python", "bash", "create_csv"]
            self.assertEqual([tool["function"]["name"] for tool in self.requests[0]["tools"]], expected_tools)
            self.assertIn('"type": "done"', response.text)
            self.assertEqual(self.runner.run.await_count, 2)
            self.assertIn(repr(command), self.runner.run.await_args_list[0].kwargs["code"])
            self.assertEqual(self.runner.run.await_args_list[1].kwargs["code"], "print(2)")
            self.assertEqual([call.kwargs["name"] for call in self.runner.run.await_args_list], ["Bash", "Python"])
            self.assertEqual(self.client.get(chat).json()["turns"][0]["file_ids"], [file_id])

            cookie = self.client.headers["Cookie"]
            self.replies.append(answer)
            with closing(TestClient(app, base_url=PUBLIC, headers={"Origin": PUBLIC, "Cookie": cookie})) as exposed:
                response = exposed.post(f"{chat}/messages", json={"text": "Hi."})
            self.assertIn('"type": "done"', response.text)
            self.assertNotIn("tools", self.requests[-1])

            self.assertEqual(self.client.put(f"{chat}/model", json={"model": "remote"}).status_code, 204)
            self.replies.append(answer)
            response = self.client.post(f"{chat}/messages", json={"text": "Hi."})
            self.assertIn('"type": "done"', response.text)
            self.assertTrue(self.requests[-1]["allow_remote"])
            self.assertEqual([tool["function"]["name"] for tool in self.requests[-1]["tools"]], expected_tools)

    def test_bash_can_retry_when_its_wrapped_command_is_too_long(self):
        chat = self.chat()
        short = "printf 'hello'"
        long = short + "\n#" + "x" * (4096 - len(short) - 2)
        error = "The wrapped runner script is too long. Shorten the tool input and try again."
        for call_id, command in (("long", long), ("short", short)):
            call = {"id": call_id, "type": "function", "function": {"name": "bash",
                    "arguments": json.dumps({"command": command})}}
            self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': [call]})}\n")
        self.replies.append(
            'event: response.output_text.delta\ndata: {"delta": "Result."}\n'
            'event: response.completed\ndata: {}\n'
        )
        with patch.dict(app.state._state, {"bash_enabled": True}):
            response = self.client.post(f"{chat}/messages", json={"text": "Run a Bash command."})
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertIn({"type": "tool_call", "id": "long", "name": "bash", "status": "failed", "error": error}, events)
        self.assertEqual(json.loads(self.requests[1]["messages"][-1]["content"]), {"error": error})
        self.assertEqual(events[-1], {"type": "done"})
        self.runner.run.assert_awaited_once()
        self.assertIn(repr(short), self.runner.run.await_args.kwargs["code"])

    def test_normal_chat_keeps_same_tools_after_upload_and_can_search_from_csv(self):
        search = SimpleNamespace(
            market="", prepare=WebSearch.prepare,
            search=AsyncMock(return_value=[SearchResult("Public report", "https://example.test/report", "Evidence")]),
        )
        self.runner.run.return_value = "Public report\n"
        chat = self.chat()
        python_call = {
            "id": "read", "type": "function",
            "function": {"name": "run_python", "arguments": json.dumps({"code": "print('Public report')"})},
        }
        search_call = {
            "id": "search", "type": "function",
            "function": {"name": "web_search", "arguments": '{"query":"Public report","language":"en"}'},
        }
        answer = ('event: response.output_text.delta\ndata: {"delta": "Here is the report [1]."}\n'
                  'event: response.completed\ndata: {}\n')
        with patch.dict(app.state._state, {"web_search": search}):
            self.replies.append(answer)
            first_reply = self.client.post(f"{chat}/messages", json={"text": "Hi."})
            self.assertIn('"type": "done"', first_reply.text)
            self.assertNotIn('"type": "csv_files"', first_reply.text)
            file_id = self.upload(chat)
            for call in (python_call, search_call):
                self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': [call]})}\n")
            self.replies.append(answer)
            response = self.client.post(f"{chat}/messages", json={"text": "Find the report.", "file_ids": [file_id]})
        self.assertIn('"type": "done"', response.text)
        definitions = self.requests[0]["tools"]
        self.assertEqual([tool["function"]["name"] for tool in definitions], ["web_search", "run_python", "create_csv"])
        self.assertTrue(all(request["tools"] == definitions for request in self.requests))
        search.search.assert_awaited_once()
        self.assertEqual(search.search.await_args.args[0].query, "Public report lang:en")
        self.assertEqual(self.client.get(f"{chat}/files/{file_id}/download").content, INPUT)

    def test_existing_database_keeps_conversation_history(self):
        path = self.store.path.with_name("legacy.sqlite3")
        old_store = ChatStore(path)
        owner, _ = old_store.create_chat(None, "existing", "local")
        old_store.save_turn(owner, "existing", ChatTurn("Question", "Answer", "local", []))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE chats ADD COLUMN legacy_flag INTEGER NOT NULL DEFAULT 0")
            db.execute("UPDATE chats SET legacy_flag = 1")
        store = ChatStore(path)
        self.assertEqual([chat["id"] for chat in store.list_chats(owner)], ["existing"])
        self.assertEqual(store.turns(owner, "existing")[0].assistant, "Answer")

    def test_spent_python_budget_withdraws_only_python_and_keeps_results(self):
        chat = self.chat()
        file_id = self.upload(chat)
        self.runner.run.side_effect = ["42\n"] * 8 + [OUTPUT.decode()]
        for number in range(8):
            call = {
                "id": f"python-{number}", "type": "function",
                "function": {"name": "run_python", "arguments": '{"code":"print(42)"}'},
            }
            self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': [call]})}\n")
        self.offer_csv()
        with patch.object(self.runner, "inspect_csv", side_effect=self.verify_output):
            response = self.client.post(f"{chat}/messages", json={
                "text": "Calculate the result with Python and export it as a CSV.", "file_ids": [file_id],
            })
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(self.runner.run.await_count, 9)
        self.assertEqual([call.kwargs["code"] for call in self.runner.run.await_args_list[:8]], ["print(42)"] * 8)
        self.assertTrue(all(request["tools"] == self.requests[0]["tools"] for request in self.requests[:8]))
        self.assertEqual([tool["function"]["name"] for tool in self.requests[8]["tools"]], ["create_csv"])
        final = self.requests[9]
        self.assertNotIn("tools", final)
        results = [json.loads(message["content"]) for message in final["messages"] if message["role"] == "tool"]
        self.assertEqual(results[:8], [{"stdout": "42\n"}] * 8)
        note = final["messages"][0]["content"]
        self.assertIn("Selected attachment (CSV). Read-only sandbox path: /input.csv.", note)
        self.assertNotIn("run_python", note)
        self.assertNotIn("csv.reader", note)
        self.assertEqual(self.client.get(chat).json()["turns"][0]["assistant"], "Result.")

    def test_shared_budget_allows_recovery_after_python_failure(self):
        chat = self.chat()
        file_id = self.upload(chat)
        first_result = PythonPreview("Archive metadata\n", stopped=False)
        diagnostic = "KeyError on line 7: 'bedrag'"
        error = "Python did not complete successfully."
        self.runner.run.side_effect = [first_result, RunnerError(error, diagnostic=diagnostic), "42\n"] + ["OK\n"] * 5
        names = ["run_python"] * 3 + ["bash"] * 5 + ["run_python"]
        for number, name in enumerate(names):
            arguments = {"code": f"print({number})"} if name == "run_python" else {"command": f"echo {number}"}
            call = {
                "id": f"call-{number}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': [call]})}\n")
        self.replies.append(
            'event: response.output_text.delta\ndata: {"delta": "It looks like an archive index."}\n'
            'event: response.completed\ndata: {}\n'
        )
        with patch.dict(app.state._state, {"bash_enabled": True}):
            events = [json.loads(line) for line in self.client.post(f"{chat}/messages?dev", json={
                "text": "What is this file for?", "file_ids": [file_id],
            }).text.splitlines()]
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(self.runner.run.await_count, 8)
        self.assertIn({"type": "tool_call", "id": "call-0", "name": "run_python",
                       "status": "completed", "truncated": True, "stopped": False}, events)
        self.assertIn({"type": "tool_call", "id": "call-1", "name": "run_python",
                       "status": "failed", "error": error, "diagnostic": diagnostic}, events)
        self.assertIn({"type": "tool_call", "id": "call-2", "name": "run_python", "status": "completed"}, events)
        self.assertEqual([tool["function"]["name"] for tool in self.requests[2]["tools"]],
                         ["run_python", "bash", "create_csv"])
        self.assertEqual(json.loads(self.requests[2]["messages"][-1]["content"]),
                         {"error": error, "diagnostic": diagnostic})
        self.assertEqual([tool["function"]["name"] for tool in self.requests[8]["tools"]], ["create_csv"])
        self.assertNotIn("tools", self.requests[9])
        self.assertIn(prompts.DEFAULT_TOOLS_CLOSED, self.requests[9]["instructions"])
        final_messages = self.requests[9]["messages"]
        self.assertEqual(final_messages[:-2], self.requests[8]["messages"])
        self.assertEqual(json.loads(self.requests[2]["messages"][-3]["content"]), {
            "stdout": "Archive metadata\n", "truncated": True, "stopped": False,
        })
        self.assertEqual(final_messages[-2]["tool_calls"][0]["id"], "call-8")
        self.assertEqual(final_messages[-1], {
            "role": "tool", "tool_call_id": "call-8",
            "content": json.dumps({"error": "No tools are available for the rest of this reply."}),
        })
        self.assertIn({"type": "tool_call", "id": "call-8", "name": "run_python", "status": "failed",
                       "error": "No tools are available for the rest of this reply."}, events)
        saved = self.client.get(chat).json()
        self.assertEqual(saved["turns"][0]["assistant"], "It looks like an archive index.")
        self.assertNotIn(diagnostic, json.dumps(saved))

    def test_follow_up_can_export_and_link_only_a_csv_that_python_read(self):
        chat = self.chat()
        file_id = self.upload(chat)
        python_call = {"id": "py_1", "type": "function", "function": {"name": "run_python",
                       "arguments": json.dumps({"code": "print(open('/input.csv').read())"})}}
        order = []

        async def run(deadline, *, code, csv_input=None, name="Python"):
            if csv_input is None:
                order.append("create")
                await asyncio.sleep(0)
                return OUTPUT.decode()
            order.append("read")
            source, _ = csv_input
            self.assertEqual(source.read(), INPUT)
            if read_status == "failed":
                raise RunnerError("The Python script failed.", diagnostic="KeyError on line 2: 'bedrag'")
            return "two records\n"

        async def inspect(deadline, source, size):
            order.append("verify")
            await asyncio.sleep(0)
            return await self.verify_output(deadline, source, size)

        self.runner.run.side_effect = run
        cases = (
            ((csv_call(),), ["create", "verify"], None),
            ((csv_call(), python_call), ["create", "verify", "read"], "completed"),
            ((python_call, csv_call()), ["read", "create", "verify"], "completed"),
            ((python_call, csv_call()), ["read", "create", "verify"], "failed"),
        )
        for calls, expected_order, read_status in cases:
            with self.subTest(order=expected_order, read_status=read_status):
                self.offer_csv(*calls)
                order.clear()
                with patch.object(self.runner, "inspect_csv", side_effect=inspect):
                    response = self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
                events = [json.loads(line) for line in response.text.splitlines()]
                self.assertEqual(events[-1], {"type": "done"})
                [output] = [event["file"] for event in events if event["type"] == "reply_file"]
                self.assertEqual(self.client.get(f"{chat}/files/{output['id']}/download").content, OUTPUT)
                self.assertEqual(order, expected_order)
                if read_status is not None:
                    self.assertIn(read_status, [event.get("status") for event in events if event.get("name") == "run_python"])
                if read_status == "failed":
                    result = next(message for message in self.requests[-1]["messages"]
                                  if message.get("tool_call_id") == "py_1")
                    self.assertIn("diagnostic", json.loads(result["content"]))
                    self.assertNotIn("diagnostic", response.text)
                expected_files = [file_id] if read_status == "completed" else []
                self.assertEqual(self.client.get(chat).json()["turns"][-1]["file_ids"], expected_files)

    def test_python_does_not_choose_between_multiple_uploads(self):
        chat = self.chat()
        self.upload(chat)
        self.upload(chat)
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "Which CSV?"}\n'
                            'event: response.completed\ndata: {}\n')
        response = self.client.post(f"{chat}/messages", json={"text": "Read a cell."})
        self.assertIn('"text": "Which CSV?"', response.text)
        [payload] = self.requests
        self.assertEqual([tool["function"]["name"] for tool in payload["tools"]], ["run_python", "create_csv"])
        self.assertIn(prompts.DEFAULT_CSV_SELECTION_REQUIRED, payload["messages"][-2]["content"])
        self.runner.run.assert_not_awaited()

    def test_create_csv_requires_local_access_and_csv_switch(self):
        cases = ((LOCAL, True, ["run_python", "create_csv"]), (LOCAL, False, ["run_python"]), (PUBLIC, True, []))
        for origin, enabled, tools in cases:
            with self.subTest(origin=origin, enabled=enabled), patch.dict(app.state._state, {"web_search": None}):
                chat = self.chat()
                self.replies.append('event: response.output_text.delta\ndata: {"delta": "Hello."}\n'
                                    'event: response.completed\ndata: {}\n')
                headers = {"Origin": origin, "Cookie": self.client.headers["Cookie"]}
                with (patch.dict(app.state._state, {"csv_enabled": enabled}),
                      closing(TestClient(app, base_url=origin, headers=headers, client=("127.0.0.1", 52000))) as client):
                    response = client.post(f"{chat}/messages", json={"text": "Hello."})
                self.assertIn('"type": "done"', response.text)
                self.assertEqual([tool["function"]["name"] for tool in self.requests[-1].get("tools", [])], tools)

    def test_csv_is_scoped_to_its_chat_and_local_entry(self):
        chat = self.chat()
        file_id = self.upload(chat)
        other = self.chat()
        self.assertEqual(self.client.post(f"{other}/messages", json={"text": "Count.", "file_ids": [file_id]}).status_code, 404)
        cookie = self.client.headers["Cookie"]
        with closing(TestClient(app, base_url=PUBLIC, headers={"Origin": PUBLIC, "Cookie": cookie})) as exposed:
            self.assertEqual(exposed.get(chat).status_code, 200)
            self.assertNotIn("files", exposed.get(chat).json())
            for path in (f"{chat}/files", f"{chat}/files/{file_id}/download"):
                self.assertEqual(exposed.get(path).status_code, 404)
            self.assertEqual(exposed.post(f"{chat}/messages", json={"text": "Count.", "file_ids": [file_id]}).status_code, 403)
        self.assertEqual(self.client.get(
            f"{chat}/files/{file_id}/download", headers={"X-Forwarded-Proto": "https"},
        ).status_code, 404)
        with closing(TestClient(app, base_url=LOCAL, headers={"Origin": LOCAL}, client=("127.0.0.1", 52001))) as guest:
            self.assertEqual(guest.post(f"{chat}/messages?dev", json={"text": "Hello."}).status_code, 404)
        self.assertEqual(self.requests, [])

    def test_voice_can_continue_after_csv_upload(self):
        chat = self.chat()
        self.upload(chat)
        settings = SimpleNamespace(language=None, runner=SimpleNamespace(vad=SimpleNamespace(enabled=True, venv="test")))
        with (
            patch.dict(app.state._state, {"voice_settings": settings, "asr_pool": None, "tts_pool": None}),
            patch("app.main.is_direct_local_request", return_value=True),
            patch("app.main.VoiceSession") as session,
        ):
            session.return_value.run = AsyncMock()
            with self.client.websocket_connect(f"{VOICE}{chat}/voice"):
                pass
            session.return_value.run.assert_awaited_once()

    def test_csv_creation_rechecks_voice_before_reserving_the_runner(self):
        voice_connected = Mock(return_value=False)
        chat = self.chat()
        chat_id = chat.rsplit("/", 1)[-1]
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        creator = CreateCSV(self.attachments, self.runner, owner, chat_id, voice_connected=voice_connected)
        prepared = creator.prepare(csv_call()["function"]["arguments"])
        voice_connected.return_value = True
        with self.assertRaisesRegex(ToolError, "Close the voice session"):
            asyncio.run(prepared.run(1))
        self.runner.run.assert_not_awaited()
        self.assertIsNone(self.attachments.csv_write_chat)

    def test_upload_and_selection_require_csv_switch_and_local_access(self):
        chat = self.chat()
        file_id = self.upload(chat)
        operations = {"files?name=fixture.csv": {"content": INPUT},
                      "messages": {"json": {"text": "Count records.", "file_ids": [file_id]}}}
        with patch.object(LLMPool, "chat_models", return_value={}):
            self.assertIs(self.client.get("/api/models").json()["csv_attachments"], True)
            for flag in ("csv_enabled", "python_csv"):
                with self.subTest(disabled=flag), patch.dict(app.state._state, {flag: False}):
                    self.assertNotIn("csv_attachments", self.client.get("/api/models").json())
                    for path, body in operations.items():
                        self.assertEqual(self.client.post(f"{chat}/{path}", **body).status_code, 403)
        headers = {"Origin": PUBLIC, "Cookie": self.client.headers["Cookie"]}
        with closing(TestClient(app, base_url=PUBLIC, headers=headers)) as exposed:
            self.assertEqual(exposed.post(f"{chat}/files?name=fixture.csv", content=INPUT).status_code, 403)
        self.runner.inspect_csv.assert_awaited_once()
        self.assertEqual(self.requests, [])

    def test_upload_keeps_live_chat_and_publishes_only_valid_csv(self):
        chat = self.chat()
        chat_id = UUID(chat.rsplit("/", 1)[-1])
        conversation = app.state.conversations[chat_id]
        headers = {"Origin": PUBLIC, "Cookie": self.client.headers["Cookie"]}
        with closing(TestClient(app, base_url=PUBLIC, headers=headers)) as exposed:
            conversation.voice_connections = 1
            response = self.client.post(f"{chat}/files?name=fixture.csv", content=INPUT)
            self.assertEqual(response.status_code, 409)
            self.runner.inspect_csv.assert_not_awaited()
            conversation.voice_connections = 0
            with patch.object(self.runner, "inspect_csv", AsyncMock(return_value="invalid\n")):
                response = self.client.post(f"{chat}/files?name=fixture.csv", content=INPUT)
                self.assertEqual(response.status_code, 422)
            self.assertEqual(self.store.file_ids(), set())
            self.assertIs(app.state.conversations[chat_id], conversation)
            file_id = self.upload(chat)
            self.assertIs(app.state.conversations[chat_id], conversation)
            saved = self.client.get(chat).json()
            self.assertEqual([file["id"] for file in saved["files"]], [file_id])
            self.assertEqual(exposed.get(f"{chat}/files/{file_id}/download").status_code, 404)

    def test_pending_reply_can_continue_after_upload(self):
        chat = self.chat()
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "Hello."}\n'
                            'event: response.completed\ndata: {}\n')
        chat_id = UUID(chat.rsplit("/", 1)[-1])
        scope = {"type": "http", "scheme": "http", "server": ("127.0.0.1", 8016),
                 "query_string": b"",
                 "client": ("127.0.0.1", 52000), "path": chat + "/messages", "app": app,
                 "headers": [(b"host", b"127.0.0.1:8016"), *(
                     (key.encode(), value.encode()) for key, value in self.client.headers.items()
                 )]}

        async def run():
            response = await send_message(chat_id, MessageRequest(text="Hello."), Request(scope))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=LOCAL,
                                         headers=self.client.headers) as client:
                uploaded = await client.post(f"{chat}/files?name=fixture.csv", content=INPUT)
            self.assertEqual(uploaded.status_code, 201)
            events = [json.loads(line) async for line in response.body_iterator]
            self.assertEqual(events[0], {"type": "csv_files"})
            self.assertEqual(events[-1], {"type": "done"})

        asyncio.run(run())
        self.assertEqual(len(self.requests), 1)

    def test_upload_rejections_do_not_publish_or_leave_staging(self):
        chat = self.chat()
        url = f"{chat}/files"
        for name in ("bad\u202e.csv", "wrong.txt", "x" * 125 + ".csv"):
            with self.subTest(name=name):
                self.assertEqual(self.client.post(url, params={"name": name}, content=INPUT).status_code, 422)
        self.assertEqual(self.client.post(f"{url}?name=x.csv", content=INPUT,
                                          headers={"Content-Length": str(MAX_CSV_BYTES + 1)}).status_code, 413)
        self.assertEqual(self.client.post(f"{url}?name=x.csv", content=iter([b"x" * MAX_CSV_BYTES, b"y"])).status_code, 413)
        self.runner.inspect_csv.assert_not_awaited()
        invalid = AsyncMock(return_value="invalid\n")
        unavailable = AsyncMock(side_effect=RunnerError("Runner unavailable"))
        for inspect, status in ((invalid, 422), (unavailable, 503), (AsyncMock(return_value="2 129\n"), 503),
                                (AsyncMock(return_value="2 records\n"), 503)):
            with patch.object(self.runner, "inspect_csv", inspect):
                response = self.client.post(f"{url}?name=x.csv", content=INPUT)
                self.assertEqual(response.status_code, status)
                if status == 503:
                    self.assertEqual(response.json()["detail"], "The CSV could not be inspected or saved.")
        self.assertEqual(self.store.file_ids(), set())
        self.assertEqual(list(self.attachments.storage.root.glob(".stage-*")), [])

    def test_upload_enforces_per_guest_and_instance_quotas(self):
        def new_guest_chat():
            self.client.cookies.clear()
            self.client.headers.pop("Cookie", None)
            return self.chat()

        with patch("app.attachments.service.MAX_FILES_PER_OWNER", 1), patch("app.attachments.service.MAX_FILES_TOTAL", 2):
            first = self.chat()
            self.upload(first)
            same_guest = self.chat()
            self.assertEqual(self.client.post(f"{same_guest}/files?name=x.csv", content=INPUT).status_code, 429)
            second = new_guest_chat()
            self.upload(second)
            third = new_guest_chat()
            self.assertEqual(self.client.post(f"{third}/files?name=x.csv", content=INPUT).status_code, 429)
        self.assertEqual(len(self.store.file_ids()), 2)
        self.assertEqual(self.runner.inspect_csv.await_count, 2)

    def test_upload_returns_service_unavailable_while_csv_writer_is_reserved(self):
        chat = self.chat()
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        with self.attachments.reserve_csv(owner, chat.rsplit("/", 1)[-1]):
            response = self.client.post(f"{chat}/files?name=fixture.csv", content=INPUT)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "Another CSV is being saved. Try again shortly.")
        self.runner.inspect_csv.assert_not_awaited()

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
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=LOCAL, headers=self.client.headers,
                ) as concurrent:
                    self.assertEqual((await concurrent.post(f"{chat}/files?name=y.csv", content=INPUT)).status_code, 503)
                    self.assertEqual((await concurrent.delete(chat)).status_code, 409)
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
        self.assertIsNone(self.attachments.csv_write_chat)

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

    def test_new_upload_refreshes_idle_chat_and_expires_with_its_guest(self):
        chat = self.chat()
        chat_id = chat.rsplit("/", 1)[-1]
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        with self.store._connect() as db:
            db.execute("UPDATE chats SET updated_at = '2000-01-01' WHERE id = ?", (chat_id,))
        file_id = self.upload(chat)
        self.attachments.expire(set())
        self.assertEqual(self.store.file_ids(), {file_id})
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at = 0 WHERE id = ?", (owner,))
        self.attachments.expire(set())
        self.assertEqual(self.store.file_ids(), set())

    def test_hourly_expiry_skips_active_reply_and_upload(self):
        state = SimpleNamespace(
            conversations={"reply": SimpleNamespace(active=True), "idle": SimpleNamespace(active=False)},
            attachments=SimpleNamespace(expire=Mock(), csv_write_chat="upload"),
        )
        with (
            patch("app.main.asyncio.sleep", side_effect=[None, asyncio.CancelledError]),
            self.assertRaises(asyncio.CancelledError),
        ):
            asyncio.run(expire_csv_periodically(state))
        state.attachments.expire.assert_called_once_with({"reply", "upload"})

    def offer_csv(self, *calls):
        self.replies += [f"event: response.completed\ndata: {json.dumps({'tool_calls': calls or (csv_call(),)})}\n",
                         'event: response.output_text.delta\ndata: {"delta": "Result."}\n'
                         'event: response.completed\ndata: {}\n']

    async def verify_output(self, deadline, source, size):
        self.assertEqual(deadline, self.runner.run.await_args.args[0])
        self.assertEqual(size, len(OUTPUT))
        self.assertEqual(source.read(), OUTPUT)
        return "2 2\n"

    def test_created_csv_is_downloadable_only_after_turn_commit(self):
        with patch.dict(app.state._state, {"web_search": SimpleNamespace(market="NL")}):
            chat = self.chat()
            chat_id = UUID(chat.rsplit("/", 1)[-1])
            conversation = app.state.conversations[chat_id]
            self.offer_csv()
            expected_responses = [reply.splitlines() for reply in self.replies]
            with patch.object(self.runner, "inspect_csv", side_effect=self.verify_output):
                response = self.client.post(f"{chat}/messages?dev", json={"text": "Make a CSV."})
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual([tool["function"]["name"] for tool in self.requests[0]["tools"]],
                         ["web_search", "run_python", "create_csv"])
        self.assertNotIn("tools", self.requests[1])
        [trace] = [event for event in events if event["type"] == "pool_trace"]
        self.assertEqual([json.loads(exchange["request"]) for exchange in trace["exchanges"]], self.requests)
        self.assertEqual([exchange["response_lines"] for exchange in trace["exchanges"]], expected_responses)
        event, done = events[-2:]
        self.assertEqual(done, {"type": "done"})
        self.assertEqual(event["type"], "reply_file")
        file = event["file"]
        self.assertEqual(file["name"], "report.csv")
        self.assertEqual(file["kind"], "output")
        self.assertEqual(file["format"], "csv")
        self.assertIs(app.state.conversations[chat_id], conversation)
        restored = self.client.get(chat).json()
        self.assertEqual(restored["turns"][0]["id"], file["origin_turn_id"])
        [record] = restored["files"]
        self.assertEqual(record["id"], file["id"])
        self.assertEqual(ChatStore(self.store.path).file_ids(), {file["id"]})
        download = f"/files/{file['id']}/download"
        self.assertEqual(self.client.get(chat + download).content, OUTPUT)
        self.assertEqual(self.client.get(self.chat() + download).status_code, 404)
        with closing(TestClient(app, base_url=PUBLIC, headers={"Cookie": self.client.headers["Cookie"]})) as exposed:
            self.assertEqual(exposed.get(chat + download).status_code, 404)
        for index, request in enumerate(self.requests):
            self.assertIs(request["allow_remote"], False)
            expected = prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
            if index:
                expected += prompts.DEFAULT_TOOLS_CLOSED
            self.assertEqual(request["instructions"], expected)
            self.assertNotIn(file["id"], json.dumps(request))
        self.assertIsNone(self.attachments.csv_write_chat)

    def test_cancelled_reply_never_publishes_generated_csv(self):
        chat = self.chat()
        self.offer_csv()

        async def stop_after_generation():
            scope = {"type": "http", "scheme": "http", "server": ("127.0.0.1", 8016),
                     "query_string": b"",
                     "client": ("127.0.0.1", 52000), "path": chat + "/messages", "app": app,
                     "headers": [(b"host", b"127.0.0.1:8016"), *(
                         (key.encode(), value.encode()) for key, value in self.client.headers.items()
                     )]}
            chat_id = UUID(chat.rsplit("/", 1)[-1])
            response = await send_message(chat_id, MessageRequest(text="Make a CSV."), Request(scope))
            async with aclosing(response.body_iterator) as events:
                async for line in events:
                    event = json.loads(line)
                    if event == {"type": "delta", "text": "Result."}:
                        self.assertEqual(self.attachments.csv_write_chat, str(chat_id))
                        self.assertEqual(self.store.file_ids(), set())
                        return
            self.fail("The final reply did not start before cancellation")

        with (patch.dict(app.state._state, {"web_search": None}),
              patch.object(self.runner, "inspect_csv", side_effect=self.verify_output)):
            asyncio.run(stop_after_generation())
        saved = self.client.get(chat).json()
        self.assertEqual(saved["turns"], [])
        self.assertEqual(self.store.file_ids(), set())
        self.assertIsNone(self.attachments.csv_write_chat)
        self.assertEqual([path.name for path in self.attachments.storage.root.iterdir()], [".lock"])

    def test_failed_output_commit_does_not_expose_a_download(self):
        chat = self.chat()
        self.offer_csv()
        with (patch.object(self.runner, "inspect_csv", side_effect=self.verify_output),
              patch.object(self.store, "save_turn", side_effect=sqlite3.OperationalError("test write failure"))):
            response = self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(events[-1]["type"], "error")
        self.assertNotIn("reply_file", response.text)
        self.assertEqual(self.client.get(chat).json()["turns"], [])
        self.assertEqual(self.store.file_ids(), set())
        self.assertIsNone(self.attachments.csv_write_chat)
        self.attachments.sweep()
        self.assertEqual([path.name for path in self.attachments.storage.root.iterdir()], [".lock"])

    def test_runner_error_is_a_tool_failure_without_a_csv_output(self):
        chat = self.chat()
        self.offer_csv()
        error = "The Python runner timed out."
        with patch.object(self.runner, "run", AsyncMock(side_effect=RunnerError(error))):
            response = self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertIn({"type": "tool_call", "id": "csv-output", "name": "create_csv",
                       "status": "failed", "error": error}, events)
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(self.store.file_ids(), set())
        self.assertIsNone(self.attachments.csv_write_chat)

    def test_create_csv_shares_storage_quota_with_uploads(self):
        chat = self.chat()
        existing = self.upload(chat)
        self.offer_csv()
        with patch("app.attachments.service.MAX_FILES_PER_OWNER", 1):
            response = self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
        self.assertIn("CSV storage is full", response.text)
        self.assertNotIn("reply_file", response.text)
        self.runner.run.assert_not_awaited()
        self.assertEqual(self.store.file_ids(), {existing})
        self.assertIsNone(self.attachments.csv_write_chat)

    def test_csv_output_counts_toward_upload_quota_and_expires(self):
        chat = self.chat()
        chat_id = chat.rsplit("/", 1)[-1]
        self.offer_csv()
        with patch.object(self.runner, "inspect_csv", side_effect=self.verify_output):
            response = self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
        self.assertIn("reply_file", response.text)
        [file_id] = self.store.file_ids()
        with patch("app.attachments.service.MAX_FILES_PER_OWNER", 1):
            response = self.client.post(f"{chat}/files?name=fixture.csv", content=INPUT)
        self.assertEqual(response.status_code, 429)
        with self.store._connect() as db:
            db.execute("UPDATE chats SET updated_at = '2000-01-01' WHERE id = ?", (chat_id,))
        self.attachments.expire(set())
        self.assertEqual(self.store.file_ids(), set())
        self.assertFalse((self.attachments.storage.root / file_id).exists())
        self.assertEqual(self.client.get(f"{chat}/files/{file_id}/download").status_code, 404)
        self.assertEqual(len(self.client.get(chat).json()["turns"]), 1)

    def test_output_insert_failure_rolls_back_turn_in_same_transaction(self):
        chat = self.chat()
        chat_id = chat.rsplit("/", 1)[-1]
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        file_id = self.upload(chat)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save_turn(owner, chat_id, ChatTurn("Write a CSV.", "Result.", "local", []),
                                 csv_output=(file_id, "report.csv", len(OUTPUT)))
        self.assertEqual(self.store.turns(owner, chat_id), [])
        self.assertEqual(self.store.file_ids(), {file_id})

    def test_unverified_output_is_not_saved(self):
        for result, error in (("2 3\n", "unexpected dimensions"), ("invalid\n", "could not be verified")):
            with self.subTest(result=result), patch.object(self.runner, "inspect_csv", AsyncMock(return_value=result)):
                chat = self.chat()
                self.offer_csv()
                response = self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
                self.assertIn(error, response.text)
                self.assertNotIn("reply_file", response.text)
                self.assertEqual([tool["function"]["name"] for tool in self.requests[-1]["tools"]], ["run_python"])
                self.assertEqual(self.store.file_ids(), set())
                self.assertIsNone(self.attachments.csv_write_chat)

    def test_create_csv_keeps_its_definition_when_the_runner_is_unavailable(self):
        chat = self.chat()
        self.offer_csv()
        with patch.object(self.runner, "available", False):
            response = self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
        self.assertIn('"type": "done"', response.text)
        first, final = self.requests
        self.assertEqual([tool["function"]["name"] for tool in first["tools"]], ["run_python", "create_csv"])
        self.assertNotIn("tools", final)
        self.assertEqual(json.loads(final["messages"][-1]["content"]),
                         {"error": "CSV creation is temporarily unavailable."})
        self.runner.run.assert_not_awaited()

    def test_create_csv_retries_invalid_arguments_once_and_runs_once(self):
        chat = self.chat()
        invalid = {"tool_calls": [csv_call("bad-filename", "sales report.csv")]}
        self.replies.append(f"event: response.completed\ndata: {json.dumps(invalid)}\n")
        self.offer_csv(csv_call("valid"), csv_call("extra"))
        with patch.object(self.runner, "inspect_csv", side_effect=self.verify_output):
            response = self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
        events = [json.loads(line) for line in response.text.splitlines()]
        calls = {event["id"]: event for event in events if event["type"] == "tool_call"}
        self.assertEqual(calls["bad-filename"]["status"], "failed")
        self.assertEqual(calls["valid"]["status"], "completed")
        self.assertEqual(calls["extra"]["status"], "failed")
        self.assertEqual(sum(event["type"] == "reply_file" for event in events), 1)
        self.assertEqual(len(self.store.file_ids()), 1)
        self.runner.run.assert_awaited_once()
        self.assertIsNone(self.attachments.csv_write_chat)

    def test_csv_creation_validates_arguments_and_escapes_text_as_data(self):
        for fields in ({"filename": "../out.csv"}, {"rows": [["a"], ["b", "c"]]},
                       {"rows": [[7]]}, {"rows": [["x" * 5000]]}):
            tool = CreateCSV(self.attachments, self.runner, "guest", "chat")
            with self.subTest(fields=str(fields)[:80]), self.assertRaises(ToolError):
                tool.prepare(json.dumps({"filename": "report.csv", "rows": OUTPUT_ROWS} | fields))
        tool = CreateCSV(self.attachments, self.runner, "guest", "chat")
        with self.assertRaisesRegex(ToolError, "Provide a .csv filename"):
            tool.prepare(json.dumps({"name": "report.csv", "rows": OUTPUT_ROWS}))
        for cell, error in (("-1+2", "spreadsheet formulas"), ("+SUM(1,2)", "spreadsheet formulas"),
                            (" =1", "spreadsheet formulas"), ("＝1", "spreadsheet formulas"),
                            ("-", "spreadsheet formulas"), ("1\u00a0234", "printable characters"),
                            ("a\u200db", "printable characters"), ("\ufeff=1+2", "printable characters")):
            tool = CreateCSV(self.attachments, self.runner, "guest", "chat")
            arguments = json.dumps({"filename": "report.csv", "rows": [[cell]]})
            with self.subTest(cell=cell):
                with self.assertRaisesRegex(ToolError, error):
                    tool.prepare(arguments)
                self.assertTrue(tool.available)
                with self.assertRaisesRegex(ToolError, error):
                    tool.prepare(arguments)
                self.assertFalse(tool.available)
        self.runner.run.assert_not_awaited()
        chat = self.chat()
        self.offer_csv()
        with patch.object(self.runner, "inspect_csv", side_effect=self.verify_output):
            self.client.post(f"{chat}/messages", json={"text": "Make a CSV."})
        code = self.runner.run.await_args.kwargs["code"]
        output_call = ast.parse(code).body[-1].value
        self.assertEqual(ast.literal_eval(output_call.args[0]), OUTPUT_ROWS)


class CSVProfileTests(unittest.TestCase):
    def test_wire_selects_fixed_code_with_own_size_limit(self):
        fields = {"op": "run", "profile": "csv-inspection", "size": 3}
        with patch.object(ipc, "_admission", return_value=("a" * 32, 1)):
            fields.update(run_id="a" * 32, admit_before_ns=1)
            with patch.object(ipc, "_read_request", return_value=fields):
                request = ipc.read_python_request(None, app_uid=1000)
                self.assertIsInstance(request, ipc.CsvRequest)
                self.assertEqual((request.code, request.size), (csv_profile.PROGRAM, 3))
            for override in ({"size": True}, {"size": csv_profile.MAX_BYTES + 1}, {"code": "print(2)"}):
                with patch.object(ipc, "_read_request", return_value=fields | override):
                    with self.assertRaises(ValueError):
                        ipc.read_python_request(None, app_uid=1000)

    def test_python_csv_request_requires_only_code_and_one_bounded_stream(self):
        fields = {"op": "run", "profile": "python-csv", "size": 3, "code": "print(2)",
                  "run_id": "a" * 32, "admit_before_ns": 1}
        with patch.object(ipc, "_admission", return_value=("a" * 32, 1)):
            with patch.object(ipc, "_read_request", return_value=fields):
                request = ipc.read_python_request(None, app_uid=1000)
                self.assertIsInstance(request, ipc.CsvRequest)
                self.assertEqual((request.code, request.size), (b"print(2)", 3))
            for override in ({"size": True}, {"size": 0}, {"size": csv_profile.MAX_BYTES + 1},
                             {"path": "/input.csv"}, {"code": " "}, {"code": "å" * 2049}, {"code": "\x00"}):
                with self.subTest(override=list(override)), patch.object(ipc, "_read_request", return_value=fields | override):
                    with self.assertRaises(ValueError):
                        ipc.read_python_request(None, app_uid=1000)

    def test_fixed_program_counts_quoted_fields_and_rejects_malformed_rows(self):
        self.addCleanup(_csv.field_size_limit, _csv.field_size_limit())
        for body, expected in (('a,b\n"quoted, field",2\n', "2 2\n"), ('a,b\n"bad', "invalid\n"),
                               ('a,"one"two\n', "invalid\n"), ("a,b\none\n", "invalid\n"),
                               ("x\n" * 10001, "invalid\n"), ("", "invalid\n")):
            with self.subTest(body=body[:20], length=len(body)), redirect_stdout(StringIO()) as output:
                fixture = StringIO(body)
                namespace = {"open": lambda path, **options: fixture}
                exec(csv_profile.PROGRAM, namespace)
                self.assertEqual(output.getvalue(), expected)
