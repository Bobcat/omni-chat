import asyncio
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from app import prompts
from app.conversation.store import ChatStore
from app.main import GUEST_COOKIE, app
from app.tools.web_search import SearchResult, WebSearch
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox.client import ProgramResult


LOCAL = "http://127.0.0.1:8016"
PUBLIC = "https://chat.example.test"


class ChatFixture(unittest.TestCase):
    def setUp(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "chats.sqlite3"
        self.store = ChatStore(database)
        self.requests = []
        self.replies = []
        self.runner = SimpleNamespace(available=True, run=AsyncMock(return_value=ProgramResult("2\n")))
        pool = LLMPool(httpx.AsyncClient(base_url="http://pool.test", transport=httpx.MockTransport(self.pool)),
                       "local", remote_chat_models=["remote"])
        self.addCleanup(asyncio.run, pool.client.aclose())
        self.enterContext(patch.dict(app.state._state, {
            "chat_store": self.store, "conversations": {}, "public_origin": PUBLIC, "sandbox_pool": self.runner,
            "web_search": None, "llm_pool": pool, "bash_enabled": False,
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

    def chat(self):
        response = self.client.post("/api/conversations")
        self.assertEqual(response.status_code, 201)
        self.client.headers["Cookie"] = f"{GUEST_COOKIE}={self.client.cookies[GUEST_COOKIE]}"
        return "/api/conversations/" + response.json()["id"]

    def offer_calls(self, *calls):
        self.replies += [f"event: response.completed\ndata: {json.dumps({'tool_calls': calls})}\n",
                         'event: response.output_text.delta\ndata: {"delta": "Result."}\n'
                         'event: response.completed\ndata: {}\n']


class ChatToolTests(ChatFixture):
    def test_next_turn_sees_only_text_with_or_without_search_live_and_after_restore(self):
        search = WebSearch(None)
        search.search = AsyncMock(return_value=[SearchResult("A source", "https://example.test/", "Answer")])
        app.state.web_search = search
        python = {"id": "p", "type": "function", "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}}
        lookup = {"id": "s", "type": "function", "function": {
            "name": "web_search", "arguments": '{"query":"two","language":"en"}',
        }}
        for calls in ([python], [python, lookup]):
            for restore in (False, True):
                with self.subTest(calls=[call["id"] for call in calls], restore=restore):
                    chat = self.chat()
                    self.offer_calls(*calls)
                    response = self.client.post(f"{chat}/messages", json={"text": "Calculate."})
                    events = [json.loads(line) for line in response.text.splitlines()]
                    self.assertEqual(events[-1], {"type": "done"})
                    activity = [event for event in events if event["type"] == "tool_call"]
                    ids = [call["id"] for call in calls]
                    self.assertEqual([event["id"] for event in activity if event["status"] == "completed"], ids)
                    active = self.requests[-1]["messages"][2:]
                    self.assertEqual(active[0]["tool_calls"], calls)
                    self.assertEqual([result["tool_call_id"] for result in active[1:]], ids)
                    if restore:
                        app.state.conversations.clear()
                        self.assertEqual(self.client.get(chat).json()["turns"][0]["tool_activity"], activity)
                    self.replies.append('event: response.output_text.delta\ndata: {"delta": "Again."}\n'
                                        'event: response.completed\ndata: {}\n')
                    response = self.client.post(f"{chat}/messages", json={"text": "Explain."})
                    self.assertIn('"type": "done"', response.text)
                    self.assertEqual(self.requests[-1]["messages"][:-2], [
                        {"role": "user", "content": "Calculate."},
                        {"role": "assistant", "content": "Result."},
                    ])

    def test_rejected_batch_keeps_the_same_event_order_on_reopen(self):
        chat = self.chat()
        first = {"id": "p", "type": "function", "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}}
        self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': [first]})}\n")
        names = ["create_csv", "unknown_tool", "run_python"]
        self.offer_calls(*[
            {"id": str(i), "type": "function", "function": {"name": name, "arguments": "{}"}}
            for i, name in enumerate(names)
        ])
        response = self.client.post(f"{chat}/messages", json={"text": "Calculate."})
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(events[-1], {"type": "done"})
        live = [event for event in events if event["type"] == "tool_call"]
        self.assertEqual([event["name"] for event in live if event["status"] == "failed"], names)
        self.runner.run.assert_awaited_once()
        app.state.conversations.clear()
        self.assertEqual(self.client.get(chat).json()["turns"][0]["tool_activity"], live)

    def test_search_remains_available_after_the_execution_budget_runs_out(self):
        chat = self.chat()
        search = WebSearch(None)
        search.search = AsyncMock(return_value=[SearchResult("A source", "https://example.test/", "Answer")])
        app.state.web_search = search
        app.state.bash_enabled = True
        calls = [{"id": f"py-{i}", "type": "function",
                  "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}} for i in range(8)]
        self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': calls})}\n")
        self.offer_calls({"id": "search", "type": "function", "function": {
            "name": "web_search", "arguments": '{"query":"weather","language":"nl"}',
        }})
        response = self.client.post(f"{chat}/messages", json={"text": "Calculate, then search."})
        self.assertIn('"type": "done"', response.text)
        self.assertEqual(self.runner.run.await_count, 8)
        search.search.assert_awaited_once()
        self.assertEqual([[t["function"]["name"] for t in req["tools"]] for req in self.requests],
                         [["web_search", "run_python", "bash"], ["web_search"], ["web_search"]])
        results = [m["tool_call_id"] for m in self.requests[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual(results, [c["id"] for c in calls] + ["search"])
        self.assertNotRegex(json.dumps(self.requests), r"attachment|/input\.csv|transcrib|create_csv")

    def test_bash_and_python_share_the_runner_and_stay_local(self):
        chat = self.chat()
        command = "echo 2"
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
            response = self.client.post(f"{chat}/messages", json={"text": "Calculate twice."})
            expected_tools = ["run_python", "bash"]
            self.assertEqual([tool["function"]["name"] for tool in self.requests[0]["tools"]], expected_tools)
            self.assertIn('"type": "done"', response.text)
            self.assertEqual(self.runner.run.await_count, 2)
            self.assertEqual(command, self.runner.run.await_args_list[0].kwargs["code"])
            self.assertEqual(self.runner.run.await_args_list[1].kwargs["code"], "print(2)")
            self.assertEqual([call.kwargs["profile"] for call in self.runner.run.await_args_list], ["bash", "python"])
            owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
            for call in self.runner.run.await_args_list:
                self.assertEqual(call.kwargs["fairness_key"], owner)
                self.assertEqual(set(call.kwargs), {"code", "profile", "fairness_key", "on_admitted"})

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
            self.assertEqual(self.requests[-1]["messages"][:-2], [
                {"role": "user", "content": "Calculate twice."},
                {"role": "assistant", "content": "Result."},
                {"role": "user", "content": "Hi."},
                {"role": "assistant", "content": "Result."},
            ])

    def test_bash_sends_the_full_command_at_the_program_limit(self):
        chat = self.chat()
        command = "printf hello\n#" + "x" * (4096 - len("printf hello\n#"))
        call = {"id": "bash", "type": "function", "function": {"name": "bash",
                "arguments": json.dumps({"command": command})}}
        self.replies.extend([
            f"event: response.completed\ndata: {json.dumps({'tool_calls': [call]})}\n",
            'event: response.output_text.delta\ndata: {"delta": "Done."}\n'
            'event: response.completed\ndata: {}\n',
        ])
        self.runner.run.return_value = ProgramResult("out", "err", 41)
        with patch.dict(app.state._state, {"bash_enabled": True}):
            response = self.client.post(f"{chat}/messages", json={"text": "Run Bash."})
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertIn({"type": "tool_call", "id": "bash", "name": "bash",
                       "round": 1, "status": "completed"}, events)
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(self.runner.run.await_args.kwargs["code"], command)
        self.assertEqual(json.loads(self.requests[-1]["messages"][-1]["content"]),
                         {"stdout": "out", "stderr": "err", "exit_code": 41})

    def test_shared_budget_allows_recovery_after_python_failure(self):
        chat = self.chat()
        first_result = ProgramResult("Archive metadata\n", stdout_truncated=True)
        diagnostic = "KeyError on line 7: 'bedrag'"
        error = "Python did not complete successfully."
        self.runner.run.side_effect = [first_result, ProgramResult("", f"SANDBOX_PYTHON_ERROR {diagnostic}\n", 1), ProgramResult("42\n")] + [ProgramResult("OK\n")] * 5
        names = ["run_python"] * 3 + ["bash"] * 5
        for number, name in enumerate(names):
            arguments = {"code": f"print({number})"} if name == "run_python" else {"command": f"echo {number}"}
            call = {
                "id": f"call-{number}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': [call]})}\n")
        self.replies.append(
            'event: response.output_text.delta\ndata: {"delta": "Done."}\n'
            'event: response.completed\ndata: {}\n'
        )
        with patch.dict(app.state._state, {"bash_enabled": True}):
            events = [json.loads(line) for line in self.client.post(f"{chat}/messages?dev", json={
                "text": "Run the checks.",
            }).text.splitlines()]
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(self.runner.run.await_count, 8)
        self.assertIn({"type": "tool_call", "id": "call-0", "name": "run_python",
                       "round": 1, "status": "completed", "truncated": True, "stopped": False}, events)
        self.assertIn({"type": "tool_call", "id": "call-1", "name": "run_python",
                       "round": 2, "status": "failed", "error": error, "diagnostic": diagnostic}, events)
        self.assertIn({"type": "tool_call", "id": "call-2", "name": "run_python",
                       "round": 3, "status": "completed"}, events)
        self.assertEqual([tool["function"]["name"] for tool in self.requests[2]["tools"]],
                         ["run_python", "bash"])
        self.assertEqual(json.loads(self.requests[2]["messages"][-1]["content"]),
                         {"error": error, "diagnostic": diagnostic})
        self.assertNotIn("tools", self.requests[8])
        self.assertIn(prompts.DEFAULT_TOOLS_CLOSED, self.requests[8]["instructions"])
        results = [m for m in self.requests[8]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], [f"call-{i}" for i in range(8)])
        self.assertEqual(json.loads(self.requests[2]["messages"][-3]["content"]), {
            "stdout": "Archive metadata\n", "truncated": True, "stopped": False,
            "stdout_truncated": True, "stderr_truncated": False,
        })
        saved = self.client.get(chat).json()
        self.assertEqual(saved["turns"][0]["assistant"], "Done.")
        self.assertNotIn(diagnostic, json.dumps(saved))
