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
from app.config import LIMITS
from app.conversation.store import GUEST_AGE_S, ChatStore
from app.main import GUEST_COOKIE, app
from app.tools.web_search import SearchResult, WebSearch
from app.upstreams.llm.client import LLMPool
from app.upstreams.sandbox.client import ProgramResult


LOCAL = "http://127.0.0.1:8016"
PUBLIC = "https://chat.example.test"


class ChatFixture(unittest.TestCase):
    tool_loop_reasoning = "always"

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
            "web_search": None, "llm_pool": pool, "new_chat_models": ["local"], "bash_enabled": False,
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
                    "max_output_tokens": 8192, "tool_loop_reasoning": self.tool_loop_reasoning,
                },
            }
            remote = {**local, "name": "remote", "resolved_backend": "openai_remote",
                      "capabilities": {**local["capabilities"], "max_output_tokens": 4096}}
            return httpx.Response(200, json={"models": [local, remote]})
        self.requests.append(json.loads(request.content))
        return httpx.Response(200, text=self.replies.pop(0))

    def chat(self):
        response = self.client.post("/api/conversations")
        self.assertEqual(response.status_code, 201)
        self.client.headers["Cookie"] = f"{GUEST_COOKIE}={self.client.cookies[GUEST_COOKIE]}"
        return "/api/conversations/" + response.json()["id"]

    def set_settings(self, chat, mode, access=True):
        result = self.client.put(f"{chat}/settings", json={"tool_history_mode": mode, "transcript_access": access})
        self.assertEqual(result.status_code, 204, result.text)

    def offer_calls(self, *calls):
        self.replies += [f"event: response.completed\ndata: {json.dumps({'tool_calls': calls})}\n",
                         'event: response.output_text.delta\ndata: {"delta": "Result."}\n'
                         'event: response.completed\ndata: {}\n']

    def voice_replies(self, chat, *, turns=1, origin=LOCAL, headers=None):
        async def run(session):
            for i in range(turns):
                await session._reply("Calculate.", f"voice-{i}")

        app.state.asr_pool = app.state.tts_pool = None
        app.state.voice_settings = SimpleNamespace(
            language=None, turn_silence_ms=560, interrupt_ms=560,
            runner=SimpleNamespace(vad=SimpleNamespace(enabled=True, venv="test")),
        )
        url = origin.replace("http", "ws", 1) + chat + "/voice"
        with patch("app.main.VoiceSession.run", run):
            with self.client.websocket_connect(url, headers={"Origin": origin, **(headers or {})}) as socket:
                for _ in range(turns):
                    while (event := socket.receive_json())["type"] not in ("done", "error"):
                        pass
                    yield event


class ChatToolTests(ChatFixture):
    def test_voice_and_text_share_tools_and_reset_budgets_for_each_reply(self):
        app.state.bash_enabled = True
        search = app.state.web_search = WebSearch(None)
        search.search = AsyncMock(return_value=[SearchResult("A source", "https://example.test/", "Answer")])
        lookups = [
            {"id": f"s{i}", "type": "function", "function": {
                "name": "web_search", "arguments": '{"query":"two","language":"en"}',
            }} for i in range(LIMITS.search_calls_per_reply)
        ]
        programs = [
            {"id": f"p{i}", "type": "function", "function": {
                "name": "run_python", "arguments": '{"code":"print(2)"}',
            }} for i in range(LIMITS.code_calls_per_reply - 1)
        ] + [{"id": "b", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 2"}'}}]
        for _ in range(3):
            self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': lookups})}\n")
            self.offer_calls(*programs)
        self.assertIn('"type": "done"', self.client.post(f"{self.chat()}/messages", json={"text": "Calculate."}).text)
        chat = self.chat()
        self.set_settings(chat, "none", False)
        events = list(self.voice_replies(chat, turns=2))
        self.assertEqual(events, [{"type": "done", "turn_id": turn["id"]}
                                  for turn in self.client.get(chat).json()["turns"]])
        self.assertEqual(len(events), 2)
        text, after_search, final = self.requests[:3]
        self.assertEqual([tool["function"]["name"] for tool in text["tools"]], ["web_search", "run_python", "bash"])
        self.assertEqual(text["instructions"], prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
                         + prompts.WEB_SEARCH_INSTRUCTIONS + prompts.CHAT_FILE_INSTRUCTIONS)
        for request in (after_search, final):
            self.assertEqual(request["tools"], text["tools"])
            self.assertEqual(request["instructions"], text["instructions"])
        self.assertNotIn("tool_choice", after_search)
        self.assertEqual(final["tool_choice"], "none")
        self.assertEqual(json.loads(after_search["messages"][-1]["content"])["search_calls_remaining"], 0)
        self.assertEqual(len(self.requests), 9)
        self.assertEqual([r["decoding"]["max_tokens"] for r in self.requests], [4096] * 9)
        for index, voice in enumerate((self.requests[3:6], self.requests[6:])):
            for typed, spoken in zip(self.requests[:3], voice):
                self.assertEqual(spoken.get("tools"), typed.get("tools"))
                self.assertEqual(spoken.get("tool_choice"), typed.get("tool_choice"))
                self.assertEqual(spoken["instructions"], typed["instructions"] + prompts.DEFAULT_VOICE_INSTRUCTIONS)
            last = voice[-1]
            results = [m for m in last["messages"] if m["role"] == "tool"][-len(lookups + programs):]
            self.assertEqual([m["tool_call_id"] for m in results], [c["id"] for c in lookups + programs])
            self.assertEqual(json.loads(results[0]["content"])["results"][0]["number"], 1 + index * len(lookups))
        self.assertEqual(search.search.await_count, 3 * LIMITS.search_calls_per_reply)
        self.assertEqual(self.runner.run.await_count, 3 * LIMITS.code_calls_per_reply)
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        self.assertTrue(all(call.kwargs["fairness_key"] == owner for call in self.runner.run.await_args_list))

    def test_public_voice_renews_only_on_speech_and_uses_the_public_sandbox(self):
        app.state.public_files = True
        chat = self.chat()
        headers = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}
        self.offer_calls({"id": "p", "type": "function",
                          "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}})
        with patch("app.conversation.store.time", return_value=1000):
            with self.store._connect() as db:
                db.execute("UPDATE guests SET expires_at = 1100")
            sync = chat + "/voice/cookie"
            self.assertIn("Max-Age=100", self.client.post(sync).headers["set-cookie"])
            [event] = self.voice_replies(chat, headers=headers)
            self.assertEqual(event["type"], "done")
            self.assertIsInstance(event["turn_id"], int)
            self.assertTrue(self.runner.run.await_args.kwargs["public"])
            self.assertFalse(self.requests[0]["allow_remote"])
            with patch("app.conversation.store.time", return_value=1005):
                self.assertIn(f"Max-Age={GUEST_AGE_S - 5}", self.client.post(sync).headers["set-cookie"])

    def test_public_and_forwarded_voice_reject_sandbox_calls(self):
        app.state.bash_enabled = True
        app.state.web_search = WebSearch(None)
        chat = self.chat()
        for origin, headers in ((PUBLIC, {"Host": "chat.example.test"}), (LOCAL, {"X-Forwarded-Proto": "https"})):
            for name, args in (("run_python", {"code": "print(2)"}), ("bash", {"command": "echo 2"})):
                with self.subTest(origin=origin, name=name):
                    call = {"id": "denied", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                    self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': [call]})}\n")
                    [error] = self.voice_replies(chat, origin=origin, headers=headers)
                    self.assertEqual(error["type"], "error")
                    self.assertEqual(error["code"], "model_error")
                    self.assertEqual(error["message"], "llm-pool requested an unavailable tool.")
                    self.assertEqual([t["function"]["name"] for t in self.requests[-1]["tools"]], ["web_search"])
                    self.assertNotIn(prompts.CHAT_FILE_INSTRUCTIONS, self.requests[-1]["instructions"])
        self.runner.run.assert_not_awaited()

    @patch("app.conversation.controller.TOOL_HISTORY_MODE", "none")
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
                    self.assertEqual(events[-1], {"type": "done", "turn_id": self.client.get(chat).json()["turns"][-1]["id"]})
                    activity = [event for event in events if event["type"] == "tool_call"]
                    ids = [call["id"] for call in calls]
                    self.assertEqual([event["id"] for event in activity if event["status"] == "completed"], ids)
                    active = self.requests[-1]["messages"][2:]
                    self.assertEqual(active[0]["tool_calls"], calls)
                    self.assertEqual([result["tool_call_id"] for result in active[1:]], ids)
                    if restore:
                        app.state.conversations.clear()
                        rows = self.client.get(chat).json()["turns"][0]["tool_activity"]
                        self.assertEqual([row["id"] for row in rows], ids)
                        for row in rows:
                            events = [e for e in activity if e["id"] == row["id"]]
                            self.assertEqual(row, {k: v for e in events for k, v in e.items()})
                    self.replies.append('event: response.output_text.delta\ndata: {"delta": "Again."}\n'
                                        'event: response.completed\ndata: {}\n')
                    response = self.client.post(f"{chat}/messages", json={"text": "Explain."})
                    self.assertIn('"type": "done"', response.text)
                    self.assertEqual(self.requests[-1]["messages"][:-2], [
                        {"role": "user", "content": "Calculate."},
                        {"role": "assistant", "content": "Result."},
                    ])

    def test_rejected_batch_keeps_the_same_final_rows_on_reopen(self):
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
        self.assertEqual(events[-1], {"type": "done", "turn_id": self.client.get(chat).json()["turns"][-1]["id"]})
        live = [event for event in events if event["type"] == "tool_call"]
        self.assertEqual([event["name"] for event in live if event["status"] == "failed"], names)
        self.runner.run.assert_awaited_once()
        app.state.conversations.clear()
        self.assertEqual(self.client.get(chat).json()["turns"][0]["tool_activity"],
                         [e for e in live if e["status"] in ("completed", "failed")])

    def test_search_remains_available_after_the_execution_budget_runs_out(self):
        self.tool_loop_reasoning = "except_when_closed"
        chat = self.chat()
        search = WebSearch(None)
        search.search = AsyncMock(return_value=[SearchResult("A source", "https://example.test/", "Answer")])
        app.state.web_search = search
        app.state.bash_enabled = True
        calls = [{"id": f"py-{i}", "type": "function",
                  "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}} for i in range(8)]
        completed = {"tool_calls": calls, "reasoning_text": "Check the result."}
        self.replies.append(f"event: response.completed\ndata: {json.dumps(completed)}\n")
        self.offer_calls({**calls[0], "id": "over"}, {"id": "search", "type": "function", "function": {
            "name": "web_search", "arguments": '{"query":"weather","language":"nl"}',
        }})
        response = self.client.post(f"{chat}/messages", json={"text": "Calculate, then search."})
        self.assertIn('"type": "done"', response.text)
        self.assertEqual(self.runner.run.await_count, 8)
        search.search.assert_awaited_once()
        self.assertEqual([[t["function"]["name"] for t in req["tools"]] for req in self.requests],
                         [["web_search", "run_python", "bash"]] * 3)
        self.assertTrue(all("tool_choice" not in request for request in self.requests))
        denied, found = [json.loads(m["content"]) for m in self.requests[-1]["messages"][-2:]]
        self.assertIn("exhausted", denied["error"])
        self.assertEqual(denied["code_calls_remaining"], 0)
        self.assertEqual(found["search_calls_remaining"], LIMITS.search_calls_per_reply - 1)
        self.assertEqual(self.requests[-1]["messages"][2]["reasoning_content"], "Check the result.")
        results = [m["tool_call_id"] for m in self.requests[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual(results, [c["id"] for c in calls] + ["over", "search"])
        for request in self.requests:
            self.assertEqual(request["instructions"].count("attachment:/output/"), 1)
            self.assertNotIn("attachment", json.dumps([request["tools"], request["messages"]]))
        self.assertNotRegex(json.dumps(self.requests), r"/input\.csv|transcrib|create_csv")

    @patch("app.conversation.controller.TOOL_HISTORY_MODE", "minimal")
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
            for tool in self.requests[0]["tools"]:
                fn = tool["function"]
                self.assertIn("MUST NOT exceed 16384 UTF-8 bytes per call.", fn["description"])
                field, = fn["parameters"]["properties"].values()
                self.assertEqual(field["maxLength"], 16_384)
                self.assertIn("rejected without execution.", fn["description"])
            for request in self.requests:
                self.assertNotIn("search", request["instructions"].lower())
                self.assertEqual(request["instructions"],
                                 prompts.DEFAULT_ASSISTANT_INSTRUCTIONS + prompts.CHAT_FILE_INSTRUCTIONS)
            self.assertIn('"type": "done"', response.text)
            self.assertEqual(self.runner.run.await_count, 2)
            self.assertEqual(command, self.runner.run.await_args_list[0].kwargs["code"])
            self.assertEqual(self.runner.run.await_args_list[1].kwargs["code"], "print(2)")
            self.assertEqual([call.kwargs["profile"] for call in self.runner.run.await_args_list], ["bash", "python"])
            owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
            for call in self.runner.run.await_args_list:
                self.assertEqual(call.kwargs["fairness_key"], owner)
                self.assertEqual(set(call.kwargs),
                                 {"code", "profile", "fairness_key", "on_admitted", "files", "public", "chat_json"})
                self.assertIsNone(call.kwargs["chat_json"])
                self.assertFalse(call.kwargs["public"])
                self.assertEqual(call.kwargs["files"], ())

            cookie = self.client.headers["Cookie"]
            self.replies.append(answer)
            with closing(TestClient(app, base_url=PUBLIC, headers={"Origin": PUBLIC, "Cookie": cookie})) as exposed:
                response = exposed.post(f"{chat}/messages", json={"text": "Hi."})
            self.assertIn('"type": "done"', response.text)
            self.assertNotIn("tools", self.requests[-1])
            self.assertNotIn(prompts.CHAT_FILE_INSTRUCTIONS, self.requests[-1]["instructions"])
            summary = "[Tools used: bash (succeeded), run_python (succeeded)]\n\nResult."
            self.assertEqual(self.requests[-1]["messages"][1]["content"], summary)

            self.assertEqual(self.client.put(f"{chat}/model", json={"model": "remote"}).status_code, 204)
            self.replies.append(answer)
            response = self.client.post(f"{chat}/messages", json={"text": "Hi."})
            self.assertIn('"type": "done"', response.text)
            self.assertTrue(self.requests[-1]["allow_remote"])
            self.assertEqual([tool["function"]["name"] for tool in self.requests[-1]["tools"]], expected_tools)
            self.assertEqual(self.requests[-1]["messages"][:-2], [
                {"role": "user", "content": "Calculate twice."},
                {"role": "assistant", "content": summary},
                {"role": "user", "content": "Hi."},
                {"role": "assistant", "content": "Result."},
            ])

    def test_bash_sends_the_full_command_at_the_program_limit(self):
        chat = self.chat()
        command = "printf hello\n#".ljust(20_480, "x")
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
                       "round": 1, "status": "completed", "exit_code": 41}, events)
        self.assertEqual(events[-1], {"type": "done", "turn_id": self.client.get(chat).json()["turns"][-1]["id"]})
        self.assertEqual(self.runner.run.await_args.kwargs["code"], command)
        self.assertEqual(json.loads(self.requests[-1]["messages"][-1]["content"]),
                         {"stdout": "out", "stderr": "err", "exit_code": 41, "code_calls_remaining": 7})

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
        self.assertEqual(events[-1], {"type": "done", "turn_id": self.client.get(chat).json()["turns"][-1]["id"]})
        self.assertEqual(self.runner.run.await_count, 8)
        self.assertIn({"type": "tool_call", "id": "call-0", "name": "run_python",
                       "round": 1, "status": "completed", "truncated": True, "stopped": False}, events)
        self.assertIn({"type": "tool_call", "id": "call-1", "name": "run_python",
                       "round": 2, "status": "failed", "error": error}, events)
        self.assertIn({"type": "tool_call", "id": "call-2", "name": "run_python",
                       "round": 3, "status": "completed"}, events)
        self.assertEqual([tool["function"]["name"] for tool in self.requests[2]["tools"]],
                         ["run_python", "bash"])
        self.assertEqual(json.loads(self.requests[2]["messages"][-1]["content"]),
                         {"error": error, "diagnostic": diagnostic, "code_calls_remaining": 6})
        self.assertEqual(self.requests[8]["tool_choice"], "none")
        self.assertEqual(self.requests[8]["instructions"], self.requests[0]["instructions"])
        results = [m for m in self.requests[8]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], [f"call-{i}" for i in range(8)])
        self.assertEqual([json.loads(m["content"])["code_calls_remaining"] for m in results], list(range(7, -1, -1)))
        self.assertEqual(json.loads(results[-1]["content"])["tool_status"], prompts.DEFAULT_TOOLS_CLOSED)
        self.assertEqual(json.loads(self.requests[2]["messages"][-3]["content"]), {
            "stdout": "Archive metadata\n", "code_calls_remaining": 7, "truncated": True, "stopped": False,
            "stdout_truncated": True, "stderr_truncated": False,
        })
        saved = self.client.get(chat).json()
        self.assertEqual(saved["turns"][0]["assistant"], "Done.")
        self.assertNotIn(diagnostic, json.dumps(saved))
