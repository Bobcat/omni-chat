import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.agent.history.render import model_history
from app.agent.prompts import reply as prompts
from app.agent.prompts.history import INTERRUPTED_MARKER
from app.agent.tool_loop import Conversation
from app.agent.tools.web_search import SearchResult, WebSearch
from app.api.access import GUEST_COOKIE
from app.api.chats import CONVERSATION_IDLE_S
from app.api.replies import MAX_MESSAGE_CHARS
from app.chats.store import ChatStore
from app.chats.turns import ChatTurn
from app.config import CONFIG_DIR, load_public_origin
from app.main import app
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.llm.trace import PoolTrace
from app.upstreams.sandbox.client import ProgramResult


ORIGIN = "https://127.0.0.1:8016"
VOICE_ORIGIN = "wss://127.0.0.1:8016"


class TestPool:
    model = "test-gemma"

    async def loaded_local_model(self):
        return None

    def __init__(self):
        self.calls = []
        self.requested_models = []
        self.requested_controls = []
        self.models = {
            self.model: {"thinking_modes": ["default", "enabled", "disabled"], "reasoning_efforts": []},
            "test-qwen": {"thinking_modes": ["default"], "reasoning_efforts": ["none", "low", "high", "xhigh"]},
        }

    async def loaded_chat_models(self, *, include_remote=False):
        return {name: {**controls, "ordered_system_messages": True, "max_output_tokens": 4096,
                       "tool_loop_reasoning": "always"}
                for name, controls in self.models.items()}

    async def chat_models(self, *, include_remote=False):
        return {name: {"is_loaded": True, "capabilities": controls} for name, controls in self.models.items()}

    async def stream_reply(self, messages, **kwargs):
        self.calls.append(messages)
        self.requested_models.append(kwargs["model"])
        self.requested_controls.append({key: kwargs[key] for key in ("thinking", "reasoning_effort") if key in kwargs})
        if messages[-1]["role"] == "tool":
            yield "Antwoord met bron [1]."
            return
        if messages[-1]["content"].endswith("Zoek dit op."):
            yield [{
                "id": "test-call", "type": "function",
                "function": {"name": "web_search", "arguments": '{"query":"test","language":"nl"}'},
            }]
            return
        yield "Antwoord."


class TestSearch(WebSearch):
    async def search(self, request):
        return [SearchResult("Testbron", "https://example.com/test", "Bewijs voor het antwoord.")]


class ConversationRoutesTests(unittest.TestCase):
    def setUp(self):
        self.client = self.browser()
        self.db = Path(self.enterContext(TemporaryDirectory())) / "chats.sqlite3"
        self.pool = TestPool()
        self.conversations = self.enterContext(patch.dict(app.state._state, {
            "conversations": {},
            "chat_store": ChatStore(self.db),
            "web_search": TestSearch(None),
            "sandbox_pool": None,
            "llm_pool": self.pool,
            "new_chat_models": [self.pool.model],
            "asr_pool": None,
            "tts_pool": None,
            "voice_settings": SimpleNamespace(
                language=None,
                turn_silence_ms=560,
                interrupt_ms=560,
                runner=SimpleNamespace(vad=SimpleNamespace(enabled=True, venv="test")),
            ),
        }))["conversations"]

    def browser(self):
        client = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        self.addCleanup(client.close)
        return client

    def new_chat(self, client=None):
        response = (client or self.client).post("/api/conversations")
        self.assertEqual(response.status_code, 201)
        return UUID(response.json()["id"])

    @patch("app.agent.tool_loop.HISTORY_TOOLS", True)
    @patch("app.agent.tool_loop.TOOL_HISTORY_MODE", "none")
    def test_api_model_uses_same_chat_and_local_tools(self):
        local_origin = "http://127.0.0.1:8016"
        public_origin = "https://chat.example.com"
        models = [
            {"name": name, "is_loaded": True, "resolved_backend": backend, "capabilities": {
                "modalities": ["text"], "multi_turn": True, "tool_calling": True,
                "ordered_system_messages": True, "reasoning_efforts": ["none", "high"],
                "max_output_tokens": 4096, "tool_loop_reasoning": "always",
                "thinking_modes": ["default", "enabled", "disabled"],
            }}
            for name, backend in (("chat", "vllm_serve"), ("api-model", "openai_remote"))
        ]
        calls = []

        def pool_response(request):
            if request.url.path == "/v1/admin/models":
                return httpx.Response(200, json={"models": models})
            self.assertEqual(request.url.path, "/v1/responses")
            payload = json.loads(request.content)
            if payload["stream"] is False:
                self.assertEqual((payload["model"], payload["thinking"], payload["allow_remote"]), ("chat", "disabled", False))
                self.assertEqual(payload["instructions"], prompts.TITLE_INSTRUCTIONS)
                self.assertNotIn("tools", payload)
                return httpx.Response(200, json={
                    "model": "chat", "output_text": "My local title", "metrics": {"engine_finish_reason": "stop"},
                })
            calls.append(payload)
            if payload["messages"][-1]["content"] == "First turn.":
                completion = {"reasoning_text": "Calculate.", "tool_calls": [{
                    "id": "py_1", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(7)\'"}'},
                }]}
                return httpx.Response(200, text=f"event: response.completed\ndata: {json.dumps(completion)}\n\n")
            return httpx.Response(200, text=(
                'event: response.output_text.delta\ndata: {"delta":"Test answer."}\n\n'
                'event: response.completed\ndata: {}\n\n'
            ))

        pool_client = httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(pool_response))
        self.addCleanup(lambda: asyncio.run(pool_client.aclose()))
        pool = LLMPool(pool_client, "chat", remote_chat_models=["api-model"])
        local = self.enterContext(closing(TestClient(
            app, base_url=local_origin, headers={"Origin": local_origin}, client=("127.0.0.1", 52900),
        )))
        public = self.enterContext(closing(TestClient(
            app, base_url=public_origin, headers={"Origin": public_origin}, client=("127.0.0.1", 52900),
        )))
        async def run_voice(session):
            self.assertTrue(session.controls["allow_remote"])
            self.assertEqual([tool.definition["function"]["name"] for tool in session.tools_for_reply()],
                             ["web_search", "bash", "search_history", "read_history"])
            await session.socket.send_json({"type": "voice_ready"})

        runner = SimpleNamespace(available=True, run=AsyncMock(return_value=ProgramResult("7\n")))
        with patch.dict(app.state._state, {
            "llm_pool": pool, "new_chat_models": ["chat"], "public_origin": public_origin, "sandbox_pool": runner,
        }):
            self.assertEqual(local.get("/api/models").json()["models"], ["chat", "api-model"])
            self.assertEqual(public.get("/api/models").json()["models"], ["chat"])
            forwarded = {"X-Forwarded-Proto": "https"}
            self.assertEqual(local.get("/api/models", headers=forwarded).json()["models"], ["chat"])

            choice = {"model": "api-model"}
            self.assertEqual(public.post("/api/conversations", json=choice).status_code, 409)
            self.assertEqual(local.post("/api/conversations", json=choice, headers=forwarded).status_code, 409)
            chat_id = str(self.new_chat(local))
            path = f"/api/conversations/{chat_id}"
            cookie = f"{GUEST_COOKIE}={local.cookies[GUEST_COOKIE]}"
            local.headers["Cookie"] = cookie
            self.assertEqual(public.get(path).status_code, 404)
            public.headers["Cookie"] = cookie
            self.assertIn('"type": "done"', local.post(f"{path}/messages", json={"text": "Local turn."}).text)
            self.assertEqual(public.put(f"{path}/model", json=choice).status_code, 409)
            self.assertEqual(local.put(f"{path}/model", json=choice).status_code, 204)
            self.assertEqual(public.get(path).status_code, 200)
            self.assertEqual(public.post(f"{path}/messages", json={"text": "Hello."}).status_code, 409)
            self.assertEqual(local.post(f"{path}/messages", headers=forwarded, json={"text": "Hello."}).status_code, 409)
            with patch("app.api.voice.VoiceSession.run", new=run_voice):
                with local.websocket_connect(f"ws://127.0.0.1:8016{path}/voice") as socket:
                    self.assertEqual(socket.receive_json()["type"], "voice_ready")

            self.assertIn('"type": "done"', local.post(f"{path}/messages", json={
                "text": "First turn.", "reasoning_effort": "high",
            }).text)
            self.conversations.clear()
            saved = local.get(path).json()
            self.assertEqual(saved["model"], "api-model")
            self.assertEqual(saved["title"], "My local title")
            self.assertEqual(saved["turns"][1]["assistant"], "Test answer.")
            self.assertIn('"type": "done"', local.post(f"{path}/messages", json={
                "text": "Follow-up.", "reasoning_effort": "high",
            }).text)
            self.assertEqual(local.put(f"{path}/model", json={"model": "chat"}).status_code, 204)
            self.assertEqual(local.get(path).json()["model"], "chat")

        ordinary_call, first, after_python, follow_up = calls
        self.assertFalse(ordinary_call["allow_remote"])
        for call, extra in ((first, []), (follow_up, ["search_history", "read_history"])):
            self.assertTrue(call["allow_remote"])
            self.assertEqual([tool["function"]["name"] for tool in call["tools"]],
                             ["web_search", "bash", *extra])
            self.assertEqual(call["messages"][-2]["role"], "system")
        local_history = [
            {"role": "user", "content": "Local turn."}, {"role": "assistant", "content": "Test answer."},
        ]
        self.assertEqual(first["messages"][:-2], local_history)
        self.assertEqual(after_python["messages"][-2]["reasoning_content"], "Calculate.")
        self.assertEqual(json.loads(after_python["messages"][-1]["content"]), {"stdout": "7\n", "stderr": "", "exit_code": 0, "code_calls_remaining": 7})
        runner.run.assert_awaited_once()
        self.assertEqual(follow_up["messages"][:-2], local_history + [
            {"role": "user", "content": "First turn."}, {"role": "assistant", "content": "Test answer."},
        ])
        self.assertEqual(follow_up["reasoning_effort"], "high")

    def test_public_origin_requires_one_exact_https_origin(self):
        for value in ("http://chat.example.com", "https://chat.example.com/path", "https://*.example.com",
                      "https://user@chat.example.com", "https://chat.example.com,https://evil.example.com"):
            with self.subTest(value=value), patch.dict(os.environ, {"OMNICHAT_PUBLIC_ORIGIN": value}):
                with self.assertRaises(ValueError):
                    load_public_origin()

    def test_published_origin_works_over_http_without_local_privileges(self):
        public = "https://chat.example.com"
        backend = "http://chat.example.com"
        proxy_headers = {"Origin": public, "X-Forwarded-Proto": "https"}
        client = TestClient(app, base_url=backend, client=("127.0.0.1", 52900))
        self.addCleanup(client.close)
        with patch.dict(app.state._state, {"public_origin": None}):
            self.assertEqual(client.post("/api/conversations", headers=proxy_headers).status_code, 403)
            # The proxy may already have supplied the public scheme to ASGI.
            public_client = TestClient(app, base_url=public, client=("127.0.0.1", 52900))
            self.addCleanup(public_client.close)
            self.assertEqual(public_client.post("/api/conversations", headers=proxy_headers).status_code, 403)

        async def reply(messages, *, tools, **kwargs):
            self.assertNotIn("bash", [tool["function"]["name"] for tool in tools])
            self.assertIsInstance(kwargs["trace"], PoolTrace)
            yield "Antwoord."

        async def run_voice(session):
            await session.socket.send_json({"type": "voice_ready"})

        runner = SimpleNamespace(available=True, run=AsyncMock())
        with (
            patch.dict(app.state._state, {"public_origin": public, "sandbox_pool": runner}),
            patch.object(self.pool, "stream_reply", reply),
            patch("app.api.voice.VoiceSession.run", new=run_voice),
        ):
            for headers in (
                {"Origin": "http://chat.example.com"},
                {"Origin": "https://evil.example.com", "X-Forwarded-Host": "evil.example.com"},
                {"Origin": public, "Host": "other.example.com", "X-Forwarded-Host": "chat.example.com"},
                [("Origin", public), ("Origin", "https://evil.example.com")],
                {},
            ):
                with self.subTest(headers=headers):
                    self.assertEqual(client.post("/api/conversations", headers=headers).status_code, 403)
            created = client.post("/api/conversations", headers=proxy_headers)
            self.assertEqual(created.status_code, 201)
            client.headers["cookie"] = f"{GUEST_COOKIE}={client.cookies[GUEST_COOKIE]}"
            path = f"/api/conversations/{created.json()['id']}"
            response = client.post(f"{path}/messages?dev", headers=proxy_headers, json={"text": "Hi"})
            self.assertEqual(response.status_code, 200)
            self.assertIn('"type": "done"', response.text)
            self.assertNotIn("pool_trace", response.text)
            with client.websocket_connect(f"ws://chat.example.com{path}/voice", headers=proxy_headers) as socket:
                self.assertEqual(socket.receive_json()["type"], "voice_ready")
        runner.run.assert_not_awaited()

    def test_text_limit_rejects_only_the_oversized_message(self):
        messages = f"/api/conversations/{self.new_chat()}/messages"
        failed = self.client.post(messages, json={"text": "x" * (MAX_MESSAGE_CHARS + 1)})
        self.assertEqual(failed.status_code, 422)
        self.assertEqual(failed.json()["detail"], "Messages can contain up to 16,000 characters.")
        valid = self.client.post(messages, json={"text": "x" * MAX_MESSAGE_CHARS})
        self.assertEqual(valid.status_code, 200)

    def test_legacy_file_routes_and_request_fields_are_gone(self):
        chat = f"/api/conversations/{self.new_chat()}"
        key = str(uuid4())
        self.assertEqual(self.client.get(f"{chat}/files").status_code, 403)
        self.assertEqual(self.client.post(f"{chat}/files").status_code, 405)
        for method, route in (("POST", "attachments"),
                              ("GET", f"files/{key}/download"), ("GET", f"jobs/{key}"), ("GET", f"jobs/{key}/download")):
            with self.subTest(method=method, route=route):
                self.assertEqual(self.client.request(method, f"{chat}/{route}").status_code, 404)
        for field in ({"file_ids": [key]}, {"attachment_id": key}):
            self.assertEqual(self.client.post(f"{chat}/messages", json={"text": "Hi.", **field}).status_code, 422)
        self.assertFalse(self.pool.calls)
        page = self.client.get("/").text
        self.assertIn('id="add-files"', page)
        self.assertNotIn('id="attach-file"', page)
        self.assertNotIn("csv_attachments", self.client.get("/api/models").json())

    def test_new_database_path_starts_empty_and_leaves_existing_chats_alone(self):
        old_chat = f"/api/conversations/{self.new_chat()}"
        self.client.post(f"{old_chat}/messages", json={"text": "Old question."})
        old_store = app.state.chat_store
        old_token = self.client.cookies[GUEST_COOKIE]
        original = self.db.read_bytes()
        path = self.db.parent / "fresh.sqlite3"
        with (patch.dict(os.environ, {"OMNICHAT_CHAT_DB": str(path)}),
              patch("app.main.load_deepseek_key", return_value=""), self.browser()):
            app.state.llm_pool = self.pool
            app.state.new_chat_models = [self.pool.model]
            self.assertEqual(self.client.get("/api/conversations").json(), [])
            self.assertEqual(self.client.get(old_chat).status_code, 404)
            self.assertEqual(self.client.post("/api/conversations").status_code, 201)
        self.assertNotEqual(self.client.cookies[GUEST_COOKIE], old_token)
        self.assertIsNone(old_store.owner(self.client.cookies[GUEST_COOKIE]))
        self.assertEqual(self.db.read_bytes(), original)

    def test_startup_creates_private_store_and_excludes_a_second_server(self):
        path = self.db.parent / "new" / "chats.sqlite3"
        with (patch.dict(os.environ, {"OMNICHAT_CHAT_DB": str(path)}),
              patch("app.main.load_deepseek_key", return_value=""), self.browser()):
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            lock = path.with_name(path.name + ".lock")
            self.assertEqual(set(path.parent.iterdir()), {path, lock})
            self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
            with patch("app.main.ChatStore") as store:
                with self.assertRaisesRegex(RuntimeError, "already owns this store"), self.browser():
                    self.fail("Startup should refuse a locked store.")
                store.assert_not_called()

    def test_chat_files_must_stay_outside_the_static_tree(self):
        static = self.db.parent / "static"
        database = static / "private/chats.sqlite3"
        with (patch.dict(os.environ, {"OMNICHAT_CHAT_DB": str(database)}),
              patch("app.main.STATIC_DIR", static), patch("app.main.load_deepseek_key", return_value=""),
              self.assertRaisesRegex(RuntimeError, "outside the static directory"), self.browser()):
            self.fail("Startup accepted a publicly served database directory.")
        self.assertFalse(static.exists())

    def test_startup_requires_a_private_database_directory_before_creating_the_lock(self):
        directory = self.db.parent / "store"
        directory.mkdir()
        path = directory / "chats.sqlite3"
        uid = os.geteuid()
        for mode, euid in ((0o755, uid), (0o775, uid), (0o700, uid + 1)):
            directory.chmod(mode)
            with (self.subTest(mode=oct(mode), euid=euid),
                  patch.dict(os.environ, {"OMNICHAT_CHAT_DB": str(path)}),
                  patch("app.main.load_deepseek_key", return_value=""),
                  patch("app.main.os.geteuid", return_value=euid)):
                with self.assertRaisesRegex(RuntimeError, "private database directory"), self.browser():
                    self.fail("Startup accepted an unsafe database directory.")
                self.assertEqual(list(directory.iterdir()), [])
                self.assertEqual(directory.stat().st_mode & 0o777, mode)

    def test_startup_refuses_a_symlink_or_shared_lock_before_creating_the_database(self):
        path = self.db.parent / "fresh.sqlite3"
        lock = path.with_name(path.name + ".lock")
        with patch.dict(os.environ, {"OMNICHAT_CHAT_DB": str(path)}), patch("app.main.load_deepseek_key", return_value=""):
            lock.symlink_to(self.db)
            with self.assertRaises(OSError), self.browser():
                self.fail("Startup followed a lock symlink.")
            lock.unlink()
            lock.touch()
            lock.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "private regular file"), self.browser():
                self.fail("Startup accepted a shared lock.")
            self.assertFalse(path.exists())

    def test_old_sandbox_flags_do_not_enable_combined_access(self):
        with patch.dict(os.environ, {
            "OMNICHAT_CHAT_DB": str(self.db), "OMNICHAT_BASH_PYTHON": "",
            "OMNICHAT_RUN_PYTHON": "1", "OMNICHAT_RUN_BASH": "1",
        }), patch("app.main.load_deepseek_key", return_value=""), self.browser():
            self.assertIsNone(app.state.sandbox_pool)

    def test_search_stays_available_on_pilot_or_public_instance(self):
        for pilot, origin in (("1", ""), ("", "https://chat.example.com")):
            with (
                self.subTest(pilot=pilot, origin=origin),
                patch.dict(os.environ, {
                    "OMNICHAT_BASH_PYTHON": pilot,
                    "OMNICHAT_PUBLIC_ORIGIN": origin,
                    "OMNICHAT_CHAT_DB": str(self.db),
                }),
                patch("app.main.load_deepseek_key", return_value="not-a-key"),
                self.browser(),
            ):
                self.assertIsInstance(app.state.web_search, WebSearch)

    def test_both_profiles_receive_selected_fields_only_on_request(self):
        requests = []

        def infer(request):
            if request.url.path == "/v1/admin/models":
                return httpx.Response(200, json={"models": [{
                    "name": self.pool.model, "is_loaded": True, "resolved_backend": "vllm_serve",
                    "capabilities": {
                        "modalities": ["text"], "multi_turn": True, "tool_calling": True,
                        "ordered_system_messages": True, **self.pool.models[self.pool.model],
                        "max_output_tokens": 8192, "reasoning_default": "enabled", "tool_loop_reasoning": "always",
                    },
                }]})
            prompt = json.loads(request.content)
            if prompt["stream"] is False:
                self.assertNotIn("Check the source first.", prompt["input"])
                return httpx.Response(503)
            requests.append(request.content.decode())
            if prompt["messages"][-1]["role"] == "tool":
                first = 'event: response.output_text.delta\ndata: {"delta":"Antwoord met bron [1]."}\n\n'
                completed = {}
            else:
                first = (
                    'event: response.reasoning_text.delta\ndata: {"delta":"Check the source first."}\n\n'
                    'event: response.reasoning_text.delta\ndata: {"delta":" Search now."}\n\n'
                )
                completed = {"tool_calls": [{
                    "id": "test-call", "type": "function",
                    "function": {"name": "web_search", "arguments": '{"query":"test","language":"nl"}'},
                }]}
            sse = first + f"event: response.completed\ndata: {json.dumps(completed)}\n\n"
            return httpx.Response(200, text=sse)

        origin = "http://127.0.0.1:8016"
        local = TestClient(
            app, base_url=origin, headers={"Origin": origin}, client=("127.0.0.1", 52900)
        )
        self.addCleanup(local.close)
        chat = f"/api/conversations/{self.new_chat(local)}"
        local.headers["cookie"] = f"{GUEST_COOKIE}={local.cookies[GUEST_COOKIE]}"
        public_origin = "https://chat.example.com"
        public = TestClient(app, base_url=public_origin, headers={"Origin": public_origin})
        self.addCleanup(public.close)

        async_client = httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(infer))
        self.addCleanup(lambda: asyncio.run(async_client.aclose()))
        with patch.dict(app.state._state, {
            "llm_pool": LLMPool(async_client, self.pool.model), "public_origin": public_origin,
        }):
            public_chat = f"/api/conversations/{self.new_chat(public)}"
            body = {"text": "Zoek dit op."}
            response = local.post(f"{chat}/messages?dev", json=body)
            self.assertEqual(response.status_code, 200)
            events = [json.loads(line) for line in response.text.splitlines()]
            reasoning = [
                {"type": "reasoning_delta", "round": 1, "text": "Check the source first."},
                {"type": "reasoning_delta", "round": 1, "text": " Search now."},
            ]
            self.assertEqual(events[:3], [{"type": "model_round", "round": 1}, *reasoning])
            self.assertEqual([(event["round"], event["status"]) for event in events if event["type"] == "tool_call"],
                             [(1, "started"), (1, "completed")])
            self.assertEqual(events[6], {"type": "model_round", "round": 2})
            first, second = [event for event in events if event["type"] == "pool_trace"]
            self.assertEqual(first["exchange"]["response"]["reasoning_text"], "Check the source first. Search now.")
            self.assertEqual(second["exchange"]["response"]["output_text"], "Antwoord met bron [1].")
            self.assertEqual(second["reuse"], len(first["exchange"]["request"]["messages"]))
            second["exchange"]["request"]["messages"][:0] = first["exchange"]["request"]["messages"]
            for event, raw in zip((first, second), requests):
                expected = json.loads(raw)
                del expected["fairness_key"], expected["allow_remote"]
                self.assertIs(expected.pop("return_prompt_text"), True)
                self.assertEqual(event["exchange"]["request"], expected)
            self.assertEqual([json.loads(req)["decoding"]["max_tokens"] for req in requests], [8192, 8192])
            self.assertNotIn("tool", [m["role"] for m in json.loads(requests[0])["messages"]])
            self.assertEqual(json.loads(requests[1])["messages"][-1]["tool_call_id"], "test-call")
            for client, path, headers in (
                (local, f"{chat}/messages", {}),
                (local, f"{chat}/messages?dev", {"X-Forwarded-For": "127.0.0.1"}),
                (public, f"{public_chat}/messages", {}),
                (public, f"{public_chat}/messages?dev", {}),
            ):
                with self.subTest(path=path, headers=headers):
                    response = client.post(path, headers=headers, json=body)
                    self.assertEqual(response.status_code, 200)
                    traces = [json.loads(line) for line in response.text.splitlines() if '"type": "pool_trace"' in line]
                    self.assertEqual(len(traces), 2 if "?dev" in path else 0)
                    self.assertNotIn("fairness_key", response.text)
                    deltas = [event for line in response.text.splitlines()
                              if (event := json.loads(line))["type"] == "reasoning_delta"]
                    self.assertEqual(deltas, reasoning)
            self.assertEqual(public.post(f"{chat}/messages?dev", json=body).status_code, 404)
            for client, path in ((local, chat), (public, public_chat)):
                saved = client.get(path).text
                self.assertNotIn("pool_trace", saved)
                self.assertNotIn("Check the source first.", saved)
            self.assertTrue(all("Check the source first." not in request for request in requests))

    def test_bash_tool_is_off_by_default_and_only_offered_on_the_pilot_listener(self):
        calls = []

        async def reply(messages, *, tools, **kwargs):
            calls.append([tool["function"]["name"] for tool in tools])
            if messages[-1]["role"] == "tool":
                result = json.loads(messages[-1]["content"])
                if "error" in result:
                    self.assertEqual(result["error"], "Bash is temporarily unavailable.")
                    yield "Python is tijdelijk onbeschikbaar."
                else:
                    self.assertEqual(result, {"stdout": "333833500", "stderr": "", "exit_code": 0, "code_calls_remaining": 7})
                    yield f"Resultaat {result['stdout']}."
            elif "bash" in calls[-1]:
                yield [{"type": "function", "id": "python-test",
                        "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(333833500)\'"}'}}]
            else:
                yield "Geen Python-proef beschikbaar."

        public_messages = f"/api/conversations/{self.new_chat()}/messages"
        pilot_origin = "http://127.0.0.1:8016"
        pilot = TestClient(app, base_url=pilot_origin, headers={"Origin": pilot_origin}, client=("127.0.0.1", 52900))
        self.addCleanup(pilot.close)
        pilot_messages = f"/api/conversations/{self.new_chat(pilot)}/messages"
        pilot.headers["cookie"] = f"{GUEST_COOKIE}={pilot.cookies[GUEST_COOKIE]}"

        def send(client, messages):
            response = client.post(messages, json={"text": "Reken het uit met Python."})
            self.assertEqual(response.status_code, 200)
            return [json.loads(line) for line in response.text.splitlines()]

        with patch.object(self.pool, "stream_reply", reply):
            self.assertFalse(any(event["type"] == "tool_call" for event in send(pilot, pilot_messages)))
            self.assertNotIn("bash", calls[-1])
            runner = SimpleNamespace(available=False, run=AsyncMock(return_value=ProgramResult("333833500")))
            with patch.dict(app.state._state, {"sandbox_pool": runner}):
                self.assertFalse(any(event["type"] == "tool_call" for event in send(self.client, public_messages)))
                unavailable = send(pilot, pilot_messages)
                self.assertEqual([event["status"] for event in unavailable if event["type"] == "tool_call"],
                                 ["failed"])
                self.assertIn("bash", calls[-2])
                self.assertEqual(calls[-1], calls[-2])
                runner.run.assert_not_awaited()
                runner.available = True
                events = send(pilot, pilot_messages)
        self.assertEqual([event["status"] for event in events if event["type"] == "tool_call"],
                         ["waiting", "completed"])
        self.assertIn({"type": "delta", "text": "Resultaat 333833500."}, events)
        self.assertIn("bash", calls[-1])
        runner.run.assert_awaited_once()
        self.assertEqual(runner.run.await_args.kwargs["code"], "python3 -c 'print(333833500)'")
        self.assertEqual(runner.run.await_args.kwargs["fairness_key"],
                         app.state.chat_store.owner(pilot.cookies[GUEST_COOKIE]))

    def test_privacy_notice_is_enabled_only_on_the_configured_public_host(self):
        public = "https://chat.example.test"
        with patch.dict(app.state._state, {"public_origin": public}):
            for origin in (public, "http://127.0.0.1:8016", "https://other.example.test"):
                with self.subTest(origin=origin), closing(TestClient(app, base_url=origin)) as client:
                    response = client.get("/")
                expected = "1" if origin == public else "0"
                self.assertIn(f'data-public-chat="{expected}"', response.text)
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_new_chat_evicts_idle_conversations_and_keeps_open_voice(self):
        idle = self.new_chat()
        active = self.new_chat()
        cutoff = monotonic() - CONVERSATION_IDLE_S - 1
        self.conversations[idle].last_activity = cutoff
        self.conversations[active].last_activity = cutoff

        async def run(session):
            await session.socket.send_json({"type": "voice_ready"})
            await session.socket.receive()

        with patch("app.api.voice.VoiceSession.run", new=run):
            with self.client.websocket_connect(f"{VOICE_ORIGIN}/api/conversations/{active}/voice") as socket:
                self.assertEqual(socket.receive_json()["type"], "voice_ready")
                new = self.new_chat()
                self.assertNotIn(idle, self.conversations)
                self.assertIn(active, self.conversations)
                self.assertIn(new, self.conversations)
                self.assertEqual(self.client.delete(f"/api/conversations/{active}").status_code, 409)
                reopened = self.client.post(f"/api/conversations/{idle}/messages", json={"text": "Hallo"})
                self.assertEqual(reopened.status_code, 200)
        self.assertEqual(self.conversations[active].voice_connections, 0)
        self.assertGreater(self.conversations[active].last_activity, cutoff)

    def test_inspect_one_saved_turn_on_both_profiles_without_renewal(self):
        public = "https://chat.example.com"
        with patch.dict(app.state._state, {"public_origin": public}):
            for origin in ("http://127.0.0.1:8016", public):
                client = self.enterContext(closing(TestClient(
                    app, base_url=origin, headers={"Origin": origin}, client=("127.0.0.1", 52900),
                )))
                chat = self.new_chat(client)
                client.headers["Cookie"] = f"{GUEST_COOKIE}={client.cookies[GUEST_COOKIE]}"
                if origin == public:
                    client.headers["X-Forwarded-Proto"] = "https"
                path = f"/api/conversations/{chat}"
                for text in ("Another turn.", "één. Zoek dit op."):
                    response = client.post(path + "/messages", json={"text": text, "request_id": str(uuid4())})
                    self.assertEqual(response.status_code, 200)
                turns = self.conversations[chat].turns
                expected = turns[1].record()
                self.assertEqual(expected["messages"][2]["role"], "tool")
                self.conversations.clear()
                app.state.chat_store = ChatStore(self.db)
                history = client.get(path).json()["turns"]
                self.assertNotIn("messages", history[1])
                self.assertNotIn("rounds", history[1])
                with patch.object(ChatStore, "turns", side_effect=AssertionError), patch.object(
                    ChatStore, "renew", side_effect=AssertionError,
                ):
                    response = client.get(f"{path}/turns/{history[1]['id']}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), expected)
                self.assertEqual(response.text, json.dumps(expected, ensure_ascii=False, indent=1))
                self.assertEqual(response.headers["content-type"], "application/json")
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                self.assertNotIn("set-cookie", response.headers)
                self.assertNotIn(chat, self.conversations)

    def test_inspection_requires_current_owner_and_matching_chat(self):
        chat, other_chat = self.new_chat(), self.new_chat()
        other = self.browser()
        self.new_chat(other)
        path = f"/api/conversations/{chat}"
        self.client.post(path + "/messages", json={"text": "Private text."})
        turn_id = self.conversations[chat].turns[0].id
        url = f"{path}/turns/{turn_id}"
        denied = [
            other.get(url + "?dev"), self.browser().get(url),
            self.client.get(f"/api/conversations/{other_chat}/turns/{turn_id}"),
            self.client.get(path + "/turns/0"), self.client.get(f"{path}/turns/{2**63}"),
        ]
        with patch("app.chats.store.time", return_value=2**40):
            denied.append(self.client.get(url))
        self.client.delete(path)
        denied.append(self.client.get(url))
        for response in denied:
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {"detail": "Chat not found."})
            self.assertEqual(response.headers["cache-control"], "no-store")

    def test_guest_cookie_is_issued_by_server(self):
        self.assertEqual(self.client.get("/api/conversations").json(), [])
        response = self.client.post("/api/conversations", headers={"Cookie": GUEST_COOKIE + "=" + "g" * 43})
        self.assertEqual(response.status_code, 201)
        cookie = response.headers["Set-Cookie"]
        for field in (GUEST_COOKIE + "=", "HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age="):
            self.assertIn(field, cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertNotEqual(self.client.cookies[GUEST_COOKIE], "g" * 43)

    def test_guest_cannot_access_another_guests_chat_even_with_id(self):
        other = self.browser()
        mine = self.new_chat()
        path = f"/api/conversations/{mine}"
        self.assertEqual(other.get("/api/conversations").json(), [])
        theirs = self.new_chat(other)
        self.assertEqual([chat["id"] for chat in other.get("/api/conversations").json()], [str(theirs)])
        self.assertEqual(other.get(path).status_code, 404)
        self.assertEqual(other.post(f"{path}/replies/{uuid4()}/status").status_code, 404)
        self.assertEqual(other.post(f"{path}/messages", json={"text": "Hallo"}).status_code, 404)
        self.assertEqual(other.put(f"{path}/model", json={"model": "test-qwen"}).status_code, 404)
        self.assertEqual(other.delete(path).status_code, 404)
        with self.assertRaises(WebSocketDisconnect) as error:
            with other.websocket_connect(f"{VOICE_ORIGIN}{path}/voice"):
                self.fail("Another guest's voice connection was accepted.")
        self.assertEqual(error.exception.code, 1008)
        self.assertEqual(self.client.get(path).status_code, 200)

    def test_foreign_origins_cannot_change_or_connect_to_owned_chat(self):
        path = f"/api/conversations/{self.new_chat()}"
        headers = {"Origin": "https://foreign.example"}
        self.assertEqual(self.client.delete(path, headers=headers).status_code, 403)
        self.assertEqual(self.client.post(f"{path}/messages", headers=headers, json={"text": "x"}).status_code, 403)
        self.assertEqual(self.client.post("/api/conversations", headers=headers).status_code, 403)
        self.assertEqual(self.client.put(f"{path}/model", json={"model": "test-qwen"}, headers=headers).status_code, 403)
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(f"{VOICE_ORIGIN}{path}/voice", headers=headers):
                self.fail("A foreign origin got a voice connection.")

    @patch("app.agent.tool_loop.TOOL_HISTORY_MODE", "none")
    def test_restart_reopens_history_and_sources_and_allows_continuation(self):
        path = f"/api/conversations/{self.new_chat()}"
        reply = self.client.post(f"{path}/messages", json={"text": "Zoek dit op."})
        self.assertEqual(reply.status_code, 200)
        self.assertIn('"type": "done"', reply.text)

        self.conversations.clear()
        app.state.chat_store = ChatStore(self.db)
        resumed = self.client.get(path)
        self.assertEqual(resumed.headers["Cache-Control"], "no-store")
        self.assertEqual(resumed.json()["title"], "Zoek dit op.")
        [turn] = resumed.json()["turns"]
        self.assertEqual(turn["user"], "Zoek dit op.")
        self.assertEqual(turn["assistant"], "Antwoord met bron [1].")
        self.assertEqual(turn["model"], self.pool.model)
        self.assertEqual(turn["tool_activity"][-1]["sources"], [
            {"number": 1, "title": "Testbron", "url": "https://example.com/test"},
        ])
        self.assertEqual(self.client.post(f"{path}/messages", json={"text": "Dank je."}).status_code, 200)
        self.assertEqual(self.pool.calls[-1][:2], [
            {"role": "user", "content": "Zoek dit op."},
            {"role": "assistant", "content": "Antwoord met bron [1]."},
        ])
        self.assertEqual(len(self.client.get(path).json()["turns"]), 2)

        self.assertEqual(self.client.delete(path).status_code, 204)
        self.assertEqual(self.client.get("/api/conversations").json(), [])
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_new_chat_takes_first_loaded_preference_and_keeps_it(self):
        app.state.new_chat_models = ["test-inkling", "test-qwen", "test-gemma"]
        self.assertEqual(self.client.get("/api/models").json()["default_model"], "test-qwen")
        first = self.client.post("/api/conversations").json()
        self.assertEqual(first["model"], "test-qwen")
        self.pool.models["test-inkling"] = self.pool.models["test-qwen"]
        self.assertEqual(self.client.get("/api/models").json()["default_model"], "test-inkling")
        self.assertEqual(self.client.post("/api/conversations").json()["model"], "test-inkling")
        explicit = self.client.post("/api/conversations", json={"model": "test-gemma"})
        self.assertEqual(explicit.json()["model"], "test-gemma")
        self.conversations.clear()
        self.assertEqual(self.client.get("/api/conversations/" + first["id"]).json()["model"], "test-qwen")
        del self.pool.models["test-inkling"], self.pool.models["test-qwen"]
        self.assertEqual(self.client.post("/api/conversations").json()["model"], "test-gemma")
        app.state.new_chat_models = ["absent"]
        self.assertIsNone(self.client.get("/api/models").json()["default_model"])
        self.assertEqual(self.client.post("/api/conversations").status_code, 409)

    @patch("app.agent.tool_loop.TOOL_HISTORY_MODE", "minimal")
    def test_select_model_for_new_and_existing_chat_and_restore_it(self):
        self.assertEqual(self.client.get("/api/models").json(), {
            "default_model": "test-gemma", "models": ["test-gemma", "test-qwen"],
            "model_controls": {name: {**values, "reasoning_default": None} for name, values in self.pool.models.items()},
            "unloaded_models": [],
            "model_display": {}, "transcript_blocked": "server",
            "chat_defaults": {"tool_history_mode": "minimal", "transcript_access": True},
        })
        created = self.client.post("/api/conversations", json={"model": "test-qwen"})
        self.assertEqual(created.status_code, 201)
        path = f"/api/conversations/{created.json()['id']}"
        self.assertEqual(self.client.get(path).json()["model"], "test-qwen")
        self.assertIn('"type": "done"', self.client.post(f"{path}/messages", json={"text": "Zoek dit op."}).text)
        self.assertEqual(self.pool.requested_models, ["test-qwen", "test-qwen"])
        self.assertEqual(self.client.put(f"{path}/model", json={"model": "test-gemma"}).status_code, 204)
        self.conversations.clear()
        app.state.chat_store = ChatStore(self.db)
        self.assertEqual(self.client.get(path).json()["model"], "test-gemma")
        self.assertIn('"type": "done"', self.client.post(f"{path}/messages", json={"text": "Dank je."}).text)
        self.assertEqual([turn["model"] for turn in self.client.get(path).json()["turns"]], ["test-qwen", "test-gemma"])
        self.assertEqual(self.pool.requested_models[-1], "test-gemma")

    def test_rejects_unavailable_model_and_changes_during_voice(self):
        removed = {"model": "test-unloaded"}
        self.assertEqual(self.client.post("/api/conversations", json=removed).status_code, 409)
        chat_id = self.new_chat()
        path = f"/api/conversations/{chat_id}"
        self.assertEqual(self.client.put(f"{path}/model", json=removed).status_code, 409)
        self.conversations[chat_id].voice_connections = 1
        self.assertEqual(self.client.put(f"{path}/model", json={"model": "test-qwen"}).status_code, 409)
        self.assertEqual(self.client.get(path).json()["model"], "test-gemma")

    def test_missing_controls_use_the_advertised_default_on_every_round(self):
        for model, default, field in (("test-qwen", "xhigh", "reasoning_effort"), ("test-gemma", "disabled", "thinking")):
            with self.subTest(model=model):
                self.pool.models[model]["reasoning_default"] = default
                created = self.client.post("/api/conversations", json={"model": model})
                path = f"/api/conversations/{created.json()['id']}/messages"
                response = self.client.post(path, json={"text": "Zoek dit op."})
                self.assertIn('"type": "done"', response.text)
                self.assertEqual(self.pool.requested_controls[-2:], [{field: default}] * 2)

    def test_reasoning_effort_is_validated_and_applies_to_every_round(self):
        self.pool.models["test-qwen"]["reasoning_default"] = "high"
        created = self.client.post("/api/conversations", json={"model": "test-qwen"})
        path = f"/api/conversations/{created.json()['id']}/messages"
        for invalid in ({"reasoning_effort": "medium"}, {"thinking": "disabled", "reasoning_effort": "none"}):
            self.assertEqual(self.client.post(path, json={"text": "Hi", **invalid}).status_code, 422)
        self.assertFalse(self.pool.calls)

        response = self.client.post(path, json={"text": "Zoek dit op.", "reasoning_effort": "none"})
        self.assertIn('"type": "done"', response.text)
        self.assertEqual(self.pool.requested_controls, [{"reasoning_effort": "none"}] * 2)

    def test_voice_uses_the_selected_thinking_mode(self):
        path = f"/api/conversations/{self.new_chat()}/voice"

        async def run(session):
            await session._reply("Een gesproken vraag.", "voice-test")

        with patch("app.api.voice.VoiceSession.run", new=run):
            with self.client.websocket_connect(f"{VOICE_ORIGIN}{path}?thinking=disabled") as socket:
                self.assertEqual(socket.receive_json()["type"], "spoken_turn")
                self.assertEqual(socket.receive_json(), {"type": "model_round", "round": 1})
                self.assertEqual(socket.receive_json()["type"], "delta")
                self.assertEqual(socket.receive_json()["type"], "done")
        self.assertEqual(self.pool.requested_controls, [{"thinking": "disabled"}])

    def test_resumed_voice_history_keeps_only_played_text(self):
        path = f"/api/conversations/{self.new_chat()}"

        async def run(session):
            async for _ in session.conversation.reply(
                self.pool, "Een gesproken vraag.", spoken=True, response_id="voice-test",
            ):
                pass
            session.conversation.playback.segments.extend([(1, "Eerst dit."), (1, "Dit hoorde ik niet.")])
            session.conversation.mark_played("voice-test", 1)
            session.conversation.finish_playback("voice-test", interrupted=True)
            await session.socket.send_json({"type": "voice_ready"})

        with patch("app.api.voice.VoiceSession.run", new=run):
            with self.client.websocket_connect(f"{VOICE_ORIGIN}{path}/voice") as socket:
                self.assertEqual(socket.receive_json()["type"], "voice_ready")

        self.conversations.clear()
        [turn] = self.client.get(path).json()["turns"]
        self.assertEqual(turn["status"], "interrupted")
        self.assertEqual(turn["assistant"], "Eerst dit.")
        self.assertEqual(self.client.post(f"{path}/messages", json={"text": "Ga door."}).status_code, 200)
        self.assertEqual(self.pool.calls[-1][1]["content"], f"Eerst dit.\n\n{INTERRUPTED_MARKER}")

    def test_stopped_text_reply_reopens_with_only_the_partial_answer(self):
        chat_id = self.new_chat()
        path = f"/api/conversations/{chat_id}"
        request_id = str(uuid4())
        history = f"{path}/replies/{request_id}/status"
        other = self.browser()
        self.new_chat(other)
        self.assertEqual(other.post(history).status_code, 404)

        async def stop_reply(partial):
            key = request_id if partial else str(uuid4())
            waiting = asyncio.Event()

            async def stream_reply(*args, **kwargs):
                yield {"type": "reasoning_delta", "text": "Private preview."}
                if partial:
                    yield partial
                waiting.set()
                await asyncio.Event().wait()

            with patch.object(self.pool, "stream_reply", stream_reply):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                    headers={"Origin": ORIGIN}, cookies=self.client.cookies,
                ) as client:
                    request = asyncio.create_task(client.post(f"{path}/messages", json={
                        "text": "Tips voor Rome.", "request_id": key,
                    }))
                    try:
                        await asyncio.wait_for(waiting.wait(), timeout=2)
                        refresh = asyncio.create_task(client.post(f"{path}/replies/{key}/status"))
                        await asyncio.sleep(0)
                        self.assertFalse(refresh.done())
                    finally:
                        request.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await request
                    outcome = (await refresh).json()
                    self.assertEqual(outcome["state"], "saved" if partial else "stopped")
                    [chat] = (await client.get("/api/conversations")).json()
                    self.assertEqual(chat["title"], "Tips voor Rome." if partial else None)

        asyncio.run(stop_reply(""))
        self.assertEqual(self.client.get(path).json()["turns"], [])
        asyncio.run(stop_reply("Tip 1. Tip 2."))
        self.conversations.clear()
        [turn] = self.client.get(path).json()["turns"]
        self.assertEqual(turn["status"], "interrupted")
        self.assertEqual(turn["user"], "Tips voor Rome.")
        self.assertEqual(turn["request_id"], request_id)
        self.assertEqual(turn["assistant"], "Tip 1. Tip 2.")
        self.assertNotIn("Private preview.", json.dumps(turn))
        self.assertEqual(self.client.post(f"{path}/messages", json={"text": "Ga verder."}).status_code, 200)
        self.assertEqual(self.pool.calls[-1][1]["content"], f"Tip 1. Tip 2.\n\n{INTERRUPTED_MARKER}")

    def test_stopped_text_only_voice_reply_reopens_as_interrupted(self):
        path = f"/api/conversations/{self.new_chat()}"

        async def run(session):
            delta_sent = asyncio.Event()

            async def stream_reply(*args, **kwargs):
                yield "Eerst dit."
                delta_sent.set()
                await asyncio.Event().wait()

            session.llm = SimpleNamespace(stream_reply=stream_reply)
            session.response_id = "voice-test"
            session.reply = asyncio.create_task(session._reply("Een gesproken vraag.", "voice-test"))
            await asyncio.wait_for(delta_sent.wait(), timeout=1)
            await session._interrupt()

        with patch("app.api.voice.VoiceSession.run", new=run):
            with self.client.websocket_connect(f"{VOICE_ORIGIN}{path}/voice") as socket:
                self.assertFalse(socket.receive_json()["audio"])
                self.assertEqual(socket.receive_json(), {"type": "model_round", "round": 1})
                self.assertEqual(socket.receive_json(), {"type": "delta", "text": "Eerst dit."})
                event = socket.receive_json()
                self.assertEqual(event["type"], "interrupted")

        self.conversations.clear()
        [turn] = self.client.get(path).json()["turns"]
        self.assertEqual(event["turn"], turn)
        self.assertEqual(turn["status"], "interrupted")
        self.assertEqual(turn["assistant"], "Eerst dit.")
        self.assertEqual(self.client.post(f"{path}/messages", json={"text": "Ga door."}).status_code, 200)
        self.assertEqual(self.pool.calls[-1][1]["content"], f"Eerst dit.\n\n{INTERRUPTED_MARKER}")


class ModelPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_clock_position_uses_model_template_setting(self):
        requests = []

        def infer(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, text=(
                'event: response.output_text.delta\ndata: {"delta":"OK"}\n\n'
                'event: response.completed\ndata: {}\n\n'
            ))

        clock = "Current server date and time at the start of this turn:"
        history = [{"role": "user", "content": "Earlier"}, {"role": "assistant", "content": "Understood."}]
        user = {"role": "user", "content": "What time is it?"}
        async with httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(infer)) as client:
            pool = LLMPool(client, "ordered")
            for model, ordered in (("ordered", True), ("leading-only", False)):
                conversation = Conversation([ChatTurn(history, model)], model=model)
                events = [event async for event in conversation.reply(
                    pool, user["content"], controls={"ordered_system_messages": ordered},
                )]
                self.assertEqual(events[-1], {"type": "done"})
                self.assertEqual(model_history(conversation.turns, "none")[:3], [*history, user])

        ordered, leading = requests
        self.assertEqual(ordered["messages"][:-2], history)
        self.assertEqual(ordered["messages"][-2]["role"], "system")
        self.assertTrue(ordered["messages"][-2]["content"].startswith(clock))
        self.assertEqual(ordered["messages"][-1], user)
        self.assertNotIn(clock, ordered["instructions"])
        self.assertEqual(ordered["instructions"], prompts.ASSISTANT_INSTRUCTIONS)
        self.assertEqual(leading["messages"], [*history, user])
        self.assertTrue(leading["instructions"].startswith(ordered["instructions"] + "\n\n" + clock))

    async def test_chat_stream_reports_measured_context_usage(self):
        def infer(request):
            self.assertEqual(json.loads(request.content)["stream_batch_ms"], 40)
            return httpx.Response(200, text=(
                'event: response.output_text.delta\ndata: {"delta":"OK"}\n\n'
                'event: response.metrics\ndata: {"metrics":{"engine_prompt_tokens":250,'
                '"engine_output_tokens":25,"engine_context_window":20480}}\n\n'
                'event: response.completed\ndata: {"finish_reason":"stop"}\n\n'
            ))

        async with httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(infer)) as client:
            pool = LLMPool(client, "test-model")
            conversation = Conversation()
            events = [event async for event in conversation.reply(pool, "Hi")]
        self.assertEqual(events, [
            {"type": "model_round", "round": 1},
            {"type": "delta", "text": "OK"},
            {"type": "context_usage", "used": 275, "limit": 20480, "model": "test-model"},
            {"type": "done"},
        ])

    async def test_only_loaded_local_text_tool_chat_profiles_are_advertised(self):
        controls = {"thinking_modes": ["default"], "reasoning_efforts": ["none", "high"], "reasoning_default": "high"}
        capabilities = {
            "modalities": ["text", "image"], "multi_turn": True, "tool_calling": True,
            "ordered_system_messages": True, "max_output_tokens": 4096, "tool_loop_reasoning": "never", **controls,
        }
        base = {"resolved_backend": "vllm_serve", "is_loaded": True, "capabilities": capabilities}
        entries = [
            {**base, "name": "chat"},
            {**base, "name": "unloaded", "is_loaded": False},
            {**base, "name": "remote", "resolved_backend": "openai_remote",
             "capabilities": capabilities},
            {**base, "name": "no-text", "capabilities": {**capabilities, "modalities": ["image"]}},
            {**base, "name": "no-history", "capabilities": {**capabilities, "multi_turn": False}},
            {**base, "name": "no-tools", "capabilities": {**capabilities, "tool_calling": False}},
        ]

        def admin(request):
            self.assertEqual(request.url.path, "/v1/admin/models")
            return httpx.Response(200, json={"models": entries})

        async with httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(admin)) as client:
            pool = LLMPool(client, "chat", remote_chat_models=["remote"], reasoning_defaults={"remote": "none"})
            local = {**controls, "ordered_system_messages": True, "remote": False, "reasoning_default": "high",
                     "max_output_tokens": 4096, "can_request_prompt": True, "tool_loop_reasoning": "never"}
            self.assertEqual(await pool.loaded_chat_models(), {"chat": local})
            self.assertEqual(await pool.loaded_chat_models(include_remote=True), {
                "chat": local, "remote": {**local, "remote": True, "reasoning_default": "none", "can_request_prompt": False},
            })

    async def test_sampling_is_delegated_to_pool_and_output_limit_follows_thinking(self):
        calls = []

        def infer(request):
            calls.append(json.loads(request.content))
            return httpx.Response(200, text="event: response.completed\ndata: {}\n\n")

        config = json.loads((CONFIG_DIR / "settings.json").read_text())["llm_pool"]
        self.assertIs(config["use_recommended_decoding"], True)
        self.assertEqual(config["reasoning_defaults"], {"deepseek-flash": "none"})
        variants = (
            ({}, 1024, 4096),
            ({"reasoning_effort": "xhigh"}, 4096, 8192),
            ({"reasoning_effort": "none"}, 1024, 4096),
            ({"reasoning_effort": "minimal"}, 4096, 8192),
            ({"thinking": "disabled"}, 1024, 4096),
            ({"thinking": "enabled"}, 4096, 8192),
        )
        async with httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(infer)) as client:
            for recommended in (True, False):
                pool = LLMPool(client, "qwen4-35b-a3b-nvfp4", use_recommended_decoding=recommended)
                for kwargs, standard, extended in variants:
                    for cap, limit in ((4096, standard), (8192, extended), (512, 512)):
                        async for _ in pool.stream_reply(
                            [{"role": "user", "content": "Hi"}], instructions="Fixture instructions.",
                            max_output_tokens=cap, **kwargs,
                        ):
                            pass
                        payload = calls[-1]
                        self.assertEqual(payload["decoding"], {"use_recommended": recommended, "max_tokens": limit})
                        self.assertEqual({k: payload[k] for k in ("thinking", "reasoning_effort") if k in payload}, kwargs)

    async def test_output_limit_without_answer_explains_why(self):
        response = (
            'event: response.reasoning_text.delta\ndata: {"delta":"Still thinking."}\n\n'
            'event: response.completed\ndata: {"finish_reason":"length"}\n\n'
        )
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text=response))
        async with httpx.AsyncClient(base_url="http://pool", transport=transport) as client:
            pool = LLMPool(client, "test-model")
            reply = pool.stream_reply(
                [{"role": "user", "content": "Hi"}], instructions="", thinking="enabled",
            )
            self.assertEqual(await anext(reply), {"type": "reasoning_delta", "text": "Still thinking."})
            with self.assertRaisesRegex(PoolError, "used its output limit before answering"):
                await anext(reply)

    async def test_selected_model_is_sent_and_never_retried_on_default(self):
        calls = []

        def infer(request):
            calls.append(json.loads(request.content))
            return httpx.Response(409, json={"detail": {"code": "model_not_loaded"}})

        async with httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(infer)) as client:
            pool = LLMPool(client, "default")
            with self.assertRaisesRegex(PoolError, "Model selected is unavailable"):
                await anext(pool.stream_reply([{"role": "user", "content": "Hi"}], instructions="", model="selected"))
        self.assertEqual([call["model"] for call in calls], ["selected"])
        self.assertIs(calls[0]["allow_remote"], False)

    async def test_spoken_reply_does_not_batch_or_publish_context_usage(self):
        requests = []
        metrics = {"engine_prompt_tokens": 20, "engine_output_tokens": 5, "engine_context_window": 4096}

        def infer(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, text=(
                'event: response.output_text.delta\ndata: {"delta":"Hi."}\n\n'
                f'event: response.metrics\ndata: {json.dumps({"metrics": metrics})}\n\n'
                'event: response.completed\ndata: {}\n\n'
            ))

        async with httpx.AsyncClient(base_url="http://pool", transport=httpx.MockTransport(infer)) as client:
            events = [event async for event in Conversation().reply(LLMPool(client, "test-model"), "Hello", spoken=True)]
        self.assertEqual(events, [
            {"type": "model_round", "round": 1}, {"type": "delta", "text": "Hi."}, {"type": "done"},
        ])
        [payload] = requests
        self.assertNotIn("stream_batch_ms", payload)
        self.assertEqual(payload["instructions"], prompts.ASSISTANT_INSTRUCTIONS + prompts.VOICE_INSTRUCTIONS)

    async def test_context_usage_requires_a_positive_integer_limit(self):
        for limit in ({}, {"engine_context_window": 0}, {"engine_context_window": "4096"}):
            with self.subTest(limit=limit):
                metrics = {"engine_prompt_tokens": 20, "engine_output_tokens": 5, **limit}
                body = (
                    f'event: response.metrics\ndata: {json.dumps({"metrics": metrics})}\n\n'
                    'event: response.completed\ndata: {}\n\n'
                )
                transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
                async with httpx.AsyncClient(base_url="http://pool", transport=transport) as client:
                    reply = LLMPool(client, "test-model").stream_reply(
                        [{"role": "user", "content": "Hello"}], instructions="", with_context_usage=True,
                    )
                    self.assertEqual([event async for event in reply], [])

    async def test_pool_trace_excludes_http_error_body(self):
        body = '{"detail":"model not loaded"}'
        transport = httpx.MockTransport(lambda request: httpx.Response(409, text=body))
        trace = PoolTrace("none", 0, True)
        async with httpx.AsyncClient(base_url="http://pool", transport=transport) as client:
            pool = LLMPool(client, "test-model")
            with self.assertRaisesRegex(PoolError, "Model test-model is unavailable"):
                await anext(pool.stream_reply([{"role": "user", "content": "Hi"}], instructions="", trace=trace))
        exchange = trace.event({"number": 1}, "model_error")["exchange"]
        self.assertEqual(exchange["request"]["model"], "test-model")
        self.assertEqual(exchange["metadata"]["state"], "prepared")
        self.assertNotIn("response", exchange)
        self.assertNotIn("model not loaded", json.dumps(exchange))

    async def test_context_limit_error_has_the_same_message_for_http_and_streams(self):
        error = {"code": "context_limit_exceeded", "message": "provider details"}
        cases = (
            (400, json.dumps({"detail": error})),
            (200, f'event: response.failed\ndata: {json.dumps({"error": error})}\n\n'),
        )
        for status, body in cases:
            with self.subTest(status=status):
                transport = httpx.MockTransport(lambda request: httpx.Response(status, text=body))
                async with httpx.AsyncClient(base_url="http://pool", transport=transport) as client:
                    reply = Conversation().reply(
                        LLMPool(client, "test-model"), "Hi", trace_pool=True,
                    )
                    round_start, trace, terminal = [event async for event in reply]
                self.assertEqual(round_start, {"type": "model_round", "round": 1})
                self.assertEqual(terminal["type"], "error")
                self.assertEqual(terminal["code"], "context_limit_exceeded")
                self.assertIn("This request exceeds the model’s context limit", terminal["message"])
                self.assertNotIn("provider details", json.dumps(trace))
                self.assertEqual(trace["exchange"]["metadata"]["error_code"], "context_limit_exceeded")

    async def test_trace_includes_only_known_round_metrics(self):
        metrics = {
            "engine_prompt_tokens": 40, "engine_output_tokens": 8, "engine_reasoning_tokens": 3,
            "engine_cached_prompt_tokens": 0, "engine_context_window": 262144, "pool_total_wall_ms": 1500,
        }
        data = f'data: {json.dumps({"metrics": {**metrics, "private": "secret"}})}'
        body = f'event: response.metrics\n{data}\n\nevent: response.completed\ndata: {{}}\n\n'
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
        trace = PoolTrace("none", 0, True)
        step = {"number": 1}
        async with httpx.AsyncClient(base_url="http://pool", transport=transport) as client:
            reply = LLMPool(client, "test-model").stream_reply(
                [{"role": "user", "content": "Hi"}], instructions="", trace=trace, with_context_usage=True, round_details=step,
            )
            self.assertEqual([event async for event in reply], [
                {"type": "context_usage", "used": 48, "limit": 262144, "model": "test-model"},
            ])
        self.assertEqual(trace.event(step)["exchange"]["response"], {"metrics": metrics})

    async def test_answer_only_tool_frame_stays_in_pool_trace(self):
        parts = [
            "<｜｜DS", "ML｜｜ calls>\n<｜｜DSML｜｜ inv", 'oke name="bash">',
            '<｜｜DSML｜｜ parameter name="code" string="true">print(42)</｜｜DSML｜｜ parameter>',
            "</｜｜DSML｜｜ invoke>\n</｜｜DSML", "｜｜ calls>",
        ]
        body = "".join(
            f'event: response.output_text.delta\ndata: {json.dumps({"delta": part}, ensure_ascii=False)}\n\n'
            for part in parts
        ) + 'event: response.completed\ndata: {}\n\n'
        messages = [
            {"role": "user", "content": "Count the rows."},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "py-1", "type": "function", "function": {"name": "bash", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "py-1", "content": '{"stdout": "42"}'},
        ]
        trace = PoolTrace("none", 0, True)
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
        async with httpx.AsyncClient(base_url="http://pool", transport=transport) as client:
            pool = LLMPool(client, "test-model")
            reply = pool.stream_reply(messages, instructions="", trace=trace)
            with self.assertRaisesRegex(PoolError, "tool instead of answering"):
                await anext(reply)
        self.assertEqual(trace.event({"number": 1})["exchange"]["response"]["output_text"], "".join(parts))
