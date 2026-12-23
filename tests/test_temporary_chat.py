import asyncio
from contextlib import closing
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import prompts
from app.config import CONFIG_DIR, LIMITS, Limits, TemporaryChatOptions
from app.conversation.temporary import TemporaryChats
from app.tools.web_search import WebSearch
from app.main import GUEST_COOKIE, app
from test_chat_tools import ChatFixture, LOCAL, PUBLIC


class TemporaryChatTests(ChatFixture):
    def setUp(self):
        super().setUp()
        options = TemporaryChatOptions(enabled=True, python=False, bash=False)
        self.registry = TemporaryChats(options)
        self.addCleanup(self.registry.close)
        app.state.temporary = self.registry
        self.key = self.start()

    def start(self):
        response = self.client.post("/api/temporary/start")
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIn("no-store", response.headers["cache-control"])
        self.client.headers["Cookie"] = f"{GUEST_COOKIE}={self.client.cookies[GUEST_COOKIE]}"
        return response.json()["key"]

    def post(self, path, *, key=None, headers=None, **options):
        response = self.client.post("/api/temporary/" + path, headers={
            "X-Temporary-Key": key or self.key, **(headers or {}),
        }, **options)
        self.assertIn("no-store", response.headers["cache-control"])
        return response

    def send(self, **fields):
        return self.post("messages", json={"model": "local", "request_id": str(uuid4()), "text": "secret", **fields})

    def assert_empty_store(self):
        self.assertEqual(self.client.get("/api/conversations").json(), [])
        with self.store._connect() as db:
            for table in ("chats", "turns"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(app.state.conversations, {})

    def test_text_uses_local_inference_and_search_without_saved_history(self):
        self.assertEqual(self.client.get("/api/models").json()["temporary_chat"]["models"], ["local"])
        app.state.web_search = WebSearch(None)
        request_id = str(uuid4())
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "answer"}\n'
                            'event: response.completed\ndata: {}\n')
        response = self.send(request_id=request_id)
        self.assertIn('"type": "done"', response.text)
        self.assertNotIn("pool_trace", response.text)
        [payload] = self.requests
        self.assertFalse(payload["allow_remote"])
        self.assertEqual([tool["function"]["name"] for tool in payload["tools"]], ["web_search"])
        session = self.registry.sessions[self.key]
        expiry = session.expires
        result = self.post("status", headers={"X-Reply-Id": request_id}).json()
        self.assertEqual(result["turns"][0]["assistant"], "answer")
        self.assertEqual(self.post("status", headers={"X-Reply-Id": str(uuid4())}).json()["turns"], [])
        self.assertNotIn("secret", self.post("status").text)
        self.assertIn("already complete", self.send(request_id=request_id).text)
        self.assertEqual(session.expires, expiry)
        self.assert_empty_store()
        self.assertEqual(self.post("end").status_code, 204)
        self.assertEqual(self.post("status").status_code, 404)
        self.assertFalse(session.chat.turns or session.turns)

    def test_provider_gets_only_the_search_query_and_count(self):
        requests = []

        def search(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [
                {"title": "Forecast", "url": "https://example.test/forecast", "summary": "Sunny"},
            ]})

        client = httpx.AsyncClient(base_url="https://search.test", transport=httpx.MockTransport(search))
        self.addCleanup(asyncio.run, client.aclose())
        app.state.web_search = WebSearch(client)
        self.offer_calls({"id": "search", "type": "function", "function": {
            "name": "web_search", "arguments": json.dumps({"query": "weather", "language": "nl"}),
        }})
        response = self.send(text="secret details from the chat")
        self.assertIn('"type": "done"', response.text)
        self.assertIn("Forecast", response.text)
        self.assertEqual(requests, [{"query": "weather lang:nl", "count": LIMITS.search_results}])
        self.assertEqual(self.requests[0]["instructions"], prompts.DEFAULT_ASSISTANT_INSTRUCTIONS)
        self.assertIn("omit personal details", self.requests[0]["tools"][0]["function"]["description"])
        self.assert_empty_store()

    def test_stop_before_and_after_first_chunk_and_explicit_close(self):
        async def stop(partial, *, close=False):
            waiting = asyncio.Event()
            reply_id = str(uuid4())

            async def stream(*args, **kwargs):
                if partial:
                    yield partial
                waiting.set()
                await asyncio.Event().wait()

            headers = {"Origin": LOCAL, "Cookie": self.client.headers["Cookie"], "X-Temporary-Key": self.key}
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 52100))
            with patch.object(app.state.llm_pool, "stream_reply", stream):
                async with httpx.AsyncClient(transport=transport, base_url=LOCAL, headers=headers) as client:
                    request = asyncio.create_task(client.post("/api/temporary/messages", json={
                        "text": "test", "request_id": reply_id, "model": "local",
                    }))
                    await asyncio.wait_for(waiting.wait(), timeout=2)
                    self.assertTrue((await client.post("/api/temporary/status")).json()["busy"])
                    if close:
                        self.assertEqual((await client.post("/api/temporary/end")).status_code, 204)
                        self.assertIn("session_ended", (await request).text)
                        return
                    request.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await request
                    response = await client.post("/api/temporary/status", headers={"X-Reply-Id": reply_id})
                    result = response.json()
                    self.assertFalse(result["busy"])
                    if partial:
                        [turn] = result["turns"]
                        self.assertTrue(turn["interrupted"])
                        self.assertEqual(turn["assistant"], partial)
                    else:
                        self.assertEqual(result["turns"], [])

        session = self.registry.sessions[self.key]
        asyncio.run(stop(""))
        self.assertEqual(session.chat._model_history("none"), [])
        asyncio.run(stop("partial answer"))
        self.assertEqual(len(session.chat.turns), 1)
        asyncio.run(stop("late answer", close=True))
        self.assertFalse(session.chat.turns or session.turns or session.writing)
        self.assert_empty_store()

    def test_confirmed_absence_rejects_a_late_post(self):
        reply_id = str(uuid4())
        self.assertEqual(self.post("status", headers={"X-Reply-Id": reply_id}).json()["turns"], [])
        self.assertIn("already complete", self.send(request_id=reply_id).text)
        self.assertFalse(self.requests)

    def test_rejects_remote_trace_and_file_fields_before_processing(self):
        self.assertEqual(self.send(model="remote").status_code, 403)
        self.assertEqual(self.send(attachment_id=str(uuid4())).status_code, 422)
        self.assertEqual(self.send(uploads=["private.txt"]).status_code, 422)
        self.assertEqual(self.send(trace_pool=True).status_code, 422)
        self.assertEqual(self.post("messages?dev", json={}).status_code, 404)
        self.assertEqual(self.send(file_ids=[str(uuid4())]).status_code, 422)
        for route in ("files", "download"):
            self.assertEqual(self.client.post("/api/temporary/" + route, headers={"X-Temporary-Key": self.key}).status_code, 404)
        self.assertEqual(self.post("messages", content=b"secret").status_code, 422)
        self.assertEqual(self.requests, [])
        self.assert_empty_store()

    def test_rejects_wrong_owner_key_proxy_origin_and_regular_routes(self):
        headers = {"X-Temporary-Key": self.key}
        self.assertEqual(self.post("status", key="wrong").status_code, 404)
        self.assertEqual(self.post("status", headers={"X-Forwarded-For": "127.0.0.1"}).status_code, 404)
        self.assertEqual(self.post("status", headers={"Origin": PUBLIC}).status_code, 403)
        self.assertEqual(self.client.post("/api/conversations", headers=headers).status_code, 403)
        self.assertEqual(self.client.post("/api/temporary/start", headers=headers).status_code, 422)
        with closing(TestClient(app, base_url=LOCAL, headers={"Origin": LOCAL}, client=("127.0.0.1", 52001))) as other:
            other.post("/api/temporary/start")
            other.headers["Cookie"] = f"{GUEST_COOKIE}={other.cookies[GUEST_COOKIE]}"
            self.assertEqual(other.post("/api/temporary/end", headers=headers).status_code, 404)
        with closing(TestClient(app, base_url=PUBLIC, headers={"Origin": PUBLIC})) as public:
            self.assertEqual(public.post("/api/temporary/start").status_code, 404)
            self.assertNotIn("temporary_chat", public.get("/api/models").json())
        with patch.dict(app.state._state, {"temporary": None}):
            self.assertEqual(self.client.post("/api/temporary/start").status_code, 404)
            self.assertNotIn("temporary_chat", self.client.get("/api/models").json())
        self.assertEqual(self.post("status").status_code, 200)
        self.assert_empty_store()

    def test_public_temporary_requires_opt_in_exact_origin_and_disclosure(self):
        path = "/api/temporary/start"
        headers = {"Host": "chat.example.test", "Origin": PUBLIC, "X-Forwarded-Proto": "https",
                   "X-Temporary-Disclosure": "accepted"}
        self.assertEqual(self.client.post(path, headers=headers).status_code, 404)
        self.registry.options = self.registry.options.model_copy(update={"public_origin": PUBLIC})
        self.assertEqual(self.client.post(path, headers=headers).status_code, 404)
        self.registry.options = self.registry.options.model_copy(update={"verified_models": ["local"]})
        self.registry.options = self.registry.options.model_copy(update={"public_origin": "https://other.test"})
        self.assertEqual(self.client.post(path, headers=headers).status_code, 404)
        self.registry.options = self.registry.options.model_copy(update={"public_origin": PUBLIC})
        for missing in ("X-Forwarded-Proto", "X-Temporary-Disclosure"):
            short = {k: v for k, v in headers.items() if k != missing}
            status = 403 if missing == "X-Temporary-Disclosure" else 404
            self.assertEqual(self.client.post(path, headers=short).status_code, status)
        self.assertEqual(self.client.post(path, headers={**headers, "Origin": LOCAL}).status_code, 403)
        self.assertEqual(self.client.post(path, headers={**headers, "Host": "unverified.test"}).status_code, 403)
        self.assertEqual(self.client.post(path, headers={**headers, "X-Forwarded-Proto": "http"}).status_code, 404)
        self.assertNotIn("temporary_chat", self.client.get("/api/models", headers={"Host": "chat.example.test"}).json())
        for name in ("X-Forwarded-Proto", "X-Temporary-Disclosure"):
            duplicate = [*headers.items(), (name, headers[name])]
            expected = 403 if name == "X-Temporary-Disclosure" else 404
            self.assertEqual(self.client.post(path, headers=duplicate).status_code, expected)
        with closing(TestClient(app, base_url=LOCAL, client=("192.0.2.10", 51000))) as remote:
            self.assertEqual(remote.post(path, headers=headers).status_code, 404)
        self.assertEqual(self.client.post(path, headers=headers).status_code, 201)

    def test_public_temporary_is_text_only_and_bound_to_its_route(self):
        self.registry.options = self.registry.options.model_copy(update={
            "public_origin": PUBLIC, "verified_models": ["local"],
            "python": True, "bash": True,
        })
        app.state.bash_enabled = True
        app.state.web_search = WebSearch(None)
        headers = {"Host": "chat.example.test", "Origin": PUBLIC, "X-Forwarded-Proto": "https",
                   "X-Temporary-Disclosure": "accepted"}
        info = self.client.get("/api/models", headers=headers).json()["temporary_chat"]
        self.assertEqual(set(info), {"models", "idle_s"})
        self.assertEqual(info["models"], ["local"])
        key = self.client.post("/api/temporary/start", headers=headers).json()["key"]
        self.assertEqual(self.post("status", key=key).status_code, 404)
        self.assertEqual(self.post("status", headers=headers).status_code, 404)
        for model in ("remote", "other"):
            response = self.post("messages", key=key, headers=headers, json={
                "request_id": str(uuid4()), "model": model, "text": "test",
            })
            self.assertEqual(response.status_code, 403)
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "answer"}\n'
                            'event: response.completed\ndata: {}\n')
        result = self.post("messages", key=key, headers=headers, json={
            "request_id": str(uuid4()), "model": "local", "text": "test",
        })
        self.assertIn('"type": "done"', result.text)
        [payload] = self.requests
        self.assertFalse(payload["allow_remote"])
        self.assertEqual([tool["function"]["name"] for tool in payload["tools"]], ["web_search"])
        self.assertEqual(payload["instructions"], prompts.DEFAULT_ASSISTANT_INSTRUCTIONS)
        call = {"id": "p", "type": "function", "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}}
        self.replies.append(f"event: response.completed\ndata: {json.dumps({'tool_calls': [call]})}\n")
        denied = self.post("messages", key=key, headers=headers, json={
            "request_id": str(uuid4()), "model": "local", "text": "test",
        })
        self.assertIn("requested an unavailable tool", denied.text)
        self.runner.run.assert_not_awaited()
        self.assertEqual(self.post("end", key=key, headers=headers).status_code, 204)
        self.assertEqual(self.post("status", key=key, headers=headers).status_code, 404)
        self.assert_empty_store()

    def enable_public(self):
        self.registry.options = self.registry.options.model_copy(update={
            "public_origin": PUBLIC, "verified_models": ["local"],
        })
        return {"Host": "chat.example.test", "Origin": PUBLIC, "X-Forwarded-Proto": "https",
                "X-Temporary-Disclosure": "accepted"}

    def test_public_capacity_reserves_local_slots_before_creating_guest_rows(self):
        headers = self.enable_public()
        path = "/api/temporary/start"
        limit = LIMITS.model_copy(update={"temporary_sessions_total": 4, "temporary_public_sessions_total": 2})
        with patch("app.conversation.temporary.LIMITS", limit), closing(TestClient(
            app, base_url=LOCAL, headers=headers, client=("127.0.0.1", 52002),
        )) as anonymous:
            for _ in range(2):
                anonymous.cookies.clear()
                self.assertEqual(anonymous.post(path).status_code, 201)
            anonymous.cookies.clear()
            self.assertEqual(anonymous.post(path).status_code, 409)
            self.assertEqual(self.client.post(path, headers=headers).status_code, 409)
            with self.store._connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM guests").fetchone()[0], 3)
            self.assertEqual(self.client.post(path).status_code, 201)
            self.assertEqual(len(self.registry.sessions), 4)

    def test_expiry_runs_without_requests_and_keeps_other_sessions(self):
        headers = self.enable_public()
        key = self.client.post("/api/temporary/start", headers=headers).json()["key"]
        expired = self.registry.sessions[key]
        expired.expires = 0

        async def sweep_once():
            with patch("app.conversation.temporary.asyncio.sleep", side_effect=[None, asyncio.CancelledError]) as sleep:
                with self.assertRaises(asyncio.CancelledError):
                    await self.registry.run()
                sleep.assert_called_with(LIMITS.temporary_sweep_s)

        asyncio.run(sweep_once())
        self.assertTrue(expired.closed)
        self.assertEqual(self.post("status", key=key, headers=headers).status_code, 404)
        self.assertEqual(self.post("status").status_code, 200)

    def test_configured_loopback_port_applies_to_local_and_public_chats(self):
        headers = self.enable_public()
        origin = "http://127.0.0.1:9707"
        path = "/api/temporary/start"
        with patch("app.main.LOOPBACK_PORT", 9707), closing(TestClient(
            app, base_url=origin, headers={"Origin": origin}, client=("127.0.0.1", 52002),
        )) as client:
            self.assertEqual(self.client.post(path).status_code, 404)
            self.assertEqual(self.client.post(path, headers=headers).status_code, 404)
            self.assertEqual(client.post(path).status_code, 201)
            self.assertEqual(client.post(path, headers=headers).status_code, 201)

    def test_privacy_notice_opens_only_on_the_public_host(self):
        headers = self.enable_public()
        self.assertIn('data-public-chat="0"', self.client.get("/").text)
        page = self.client.get("/", headers=headers).text
        self.assertIn('data-public-chat="1"', page)
        self.assertNotIn('data-provider=', page)

    def test_proxy_headers_never_grant_local_tools(self):
        for name in ("cf-ray", "cf-connecting-ip", "cf-visitor", "via", "x-real-ip"):
            headers = {name: "test"}
            info = self.client.get("/api/models", headers=headers).json()
            self.assertNotIn("temporary_chat", info)

    def test_only_confirmed_idle_session_can_be_replaced(self):
        second = self.start()
        first = self.registry.sessions[self.key]
        path = "/api/temporary/start"
        choices = self.client.post(path).json()["choices"]
        self.assertEqual(len(choices), 2)
        self.assertEqual(set(choices[0]), {"replacement", "started", "last"})
        headers = {"X-Replace-Session": choices[0]["replacement"]}
        first.touch()
        self.assertEqual(self.client.post(path, headers=headers).status_code, 409)
        headers["X-Replace-Session"] = first.replacement

        async def replying():
            with first.operation():
                self.assertEqual(self.client.post(path, headers=headers).status_code, 409)
                self.assertEqual(len(self.client.post(path).json()["choices"]), 1)

        asyncio.run(replying())
        self.assertEqual(self.client.post(path, headers=headers).status_code, 201)
        self.assertEqual(self.post("status").status_code, 404)
        self.assertEqual(self.post("status", key=second).status_code, 200)
        self.assertEqual(len(self.registry.sessions), 2)

    def test_local_temporary_tool_permissions_are_independent(self):
        for python, bash, enabled, expected in (
            (False, False, True, []), (True, False, True, ["run_python"]),
            (False, True, True, ["bash"]), (True, True, False, ["run_python"]),
        ):
            with self.subTest(python=python, bash=bash, enabled=enabled):
                self.registry.options = self.registry.options.model_copy(update={"python": python, "bash": bash})
                app.state.bash_enabled = enabled
                self.replies.append('event: response.output_text.delta\ndata: {"delta": "answer"}\n'
                                    'event: response.completed\ndata: {}\n')
                self.assertIn('"type": "done"', self.send().text)
                payload = self.requests[-1]
                self.assertEqual([t["function"]["name"] for t in payload.get("tools", [])], expected)
                self.assertEqual(payload["instructions"], prompts.DEFAULT_ASSISTANT_INSTRUCTIONS)
        self.assert_empty_store()

    def test_local_execution_tools_use_the_temporary_guest_and_leave_no_history(self):
        self.registry.options = self.registry.options.model_copy(update={"python": True, "bash": True})
        app.state.bash_enabled = True
        self.offer_calls(
            {"id": "p", "type": "function", "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}},
            {"id": "b", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 2"}'}},
        )
        request_id = str(uuid4())
        self.assertIn('"type": "done"', self.send(request_id=request_id).text)
        self.assertEqual([tool["function"]["name"] for tool in self.requests[0]["tools"]], ["run_python", "bash"])
        owner = self.registry.sessions[self.key].owner
        self.assertEqual([call.kwargs["fairness_key"] for call in self.runner.run.await_args_list], [owner, owner])
        self.assertEqual(self.registry.sessions[self.key].chat._model_history("none"), [
            {"role": "user", "content": "secret"},
            {"role": "assistant", "content": "Result."},
        ])
        [turn] = self.post("status", headers={"X-Reply-Id": request_id}).json()["turns"]
        self.assertNotIn("tool_outcomes", turn)
        self.assertEqual(turn["assistant"], "Result.")
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "OK"}\nevent: response.completed\ndata: {}\n')
        with patch("app.conversation.controller.TOOL_HISTORY_MODE", "minimal"):
            self.assertIn('"type": "done"', self.send(text="Explain.").text)
            self.assertFalse(self.requests[-1]["allow_remote"])
            self.assertEqual(self.requests[-1]["messages"][1], {
                "role": "assistant", "content": "[Tools used: run_python (succeeded), bash (succeeded)]\n\nResult.",
            })
            session = self.registry.sessions[self.key]
            self.assertEqual(self.post("end").status_code, 204)
            self.assertFalse(session.chat.turns or session.turns)
        self.assert_empty_store()

    def test_structured_history_stays_in_temporary_session_and_is_removed_on_close(self):
        self.registry.options = self.registry.options.model_copy(update={"python": True})
        call = {"id": "p", "type": "function", "function": {"name": "run_python", "arguments": '{"code":"print(2)"}'}}
        for mode, result in (("placeholder", "[Tool succeeded. Result omitted.]"), ("full", '{"stdout": "2\\n"}')):
            with self.subTest(mode=mode), patch("app.conversation.controller.TOOL_HISTORY_MODE", mode):
                session = self.registry.sessions[self.key]
                request_id = str(uuid4())
                self.offer_calls(call)
                self.assertIn('"type": "done"', self.send(request_id=request_id).text)
                status = self.post("status", headers={"X-Reply-Id": request_id})
                self.assertNotRegex(status.text, "tool_rounds|tool_outcomes|stdout|print")
                self.replies.append('event: response.output_text.delta\ndata: {"delta":"OK"}\nevent: response.completed\ndata: {}\n')
                self.assertIn('"type": "done"', self.send(text="Explain.").text)
                self.assertFalse(self.requests[-1]["allow_remote"])
                self.assertEqual(self.requests[-1]["messages"][1:3], [
                    {"role": "assistant", "content": "", "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": "p", "content": result},
                ])
                self.assertEqual(self.post("end").status_code, 204)
                self.assertFalse(session.chat.turns or session.turns)
                self.assert_empty_store()
                if mode == "placeholder":
                    self.key = self.start()

    def test_stream_over_limit_does_not_commit_half_a_turn(self):
        limits = LIMITS.model_copy(update={"temporary_content_bytes": 200})
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "' + "é" * 100 +
                            '"}\nevent: response.completed\ndata: {}\n')
        with patch("app.conversation.temporary.LIMITS", limits):
            events = [json.loads(line) for line in self.send().text.splitlines()]
        self.assertEqual(events[-1]["code"], "temporary_limit")
        self.assertFalse(self.registry.sessions[self.key].chat.turns)
        self.assert_empty_store()

    def test_end_revokes_before_cancelling_inflight_work(self):
        async def exercise():
            started = asyncio.Event()
            session = self.registry.sessions[self.key]

            async def write():
                with session.operation():
                    started.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(write())
            await started.wait()
            self.registry.end(self.key)
            self.assertIsNone(self.registry.find(session.owner, self.key))
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaises(asyncio.CancelledError):
                session.charge("late reply")
            self.assertFalse(session.writing)

        asyncio.run(exercise())


class LimitTests(unittest.TestCase):
    def test_startup_uses_only_an_opted_in_loopback_pool_for_temporary_chats(self):
        settings = json.loads((CONFIG_DIR / "settings.json").read_text())
        for enabled, pool, status in (
            (False, "http://127.0.0.1:9999", 404),
            (True, "http://pool.example.test", 404),
            (True, "http://127.0.0.1:9999", 201),
        ):
            settings["temporary_chat"]["enabled"] = enabled
            with (self.subTest(enabled=enabled, pool=pool), TemporaryDirectory() as root,
                  patch.dict(app.state._state), patch.dict(os.environ, {
                      "OMNICHAT_CHAT_DB": root + "/chats.sqlite3", "OMNICHAT_LLM_POOL_URL": pool,
                      "OMNICHAT_PUBLIC_ORIGIN": "",
                  }), patch("app.main.load_deepseek_key", return_value=""),
                  patch("app.main.load_settings", return_value=settings),
                  TestClient(app, base_url=LOCAL, headers={"Origin": LOCAL}, client=("127.0.0.1", 52000)) as client):
                self.assertEqual(client.post("/api/temporary/start").status_code, status)
                self.assertEqual(client.get("/api/conversations").json(), [])

    def test_configuration_rejects_unsafe_values(self):
        defaults = json.loads((CONFIG_DIR / "settings.json").read_text())
        self.assertFalse(any(defaults["temporary_chat"].values()))
        for updates in ({"temporary_public_sessions_total": LIMITS.temporary_sessions_total},
                        {"message_chars": True}, {"temporary_idle_s": 0}, {"code_bytes": 4097},
                        {"voice_frame_bytes": 1000}, {"voice_frame_bytes": 2561}, {"message_timeout_s": 0},
                        {"unknown": 2}, {"final_reply_reserve_s": 60}):
            with self.subTest(updates=updates), self.assertRaises(ValidationError):
                Limits.model_validate({**LIMITS.model_dump(), **updates})
