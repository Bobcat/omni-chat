import asyncio
from contextlib import closing
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import CONFIG_DIR, LIMITS, Limits, TemporaryChatOptions
from app.conversation.temporary import TemporaryChats, protected_memory, protected_inference, public_route
from app.tools.web_search import WebSearch
from app.main import GUEST_COOKIE, app
from test_csv_attachments import CSVFixture, INPUT, LOCAL, OUTPUT, PUBLIC


class TemporaryChatTests(CSVFixture):
    def setUp(self):
        super().setUp()
        options = TemporaryChatOptions(enabled=True, python=False, bash=False, csv_upload=False, create_csv=False)
        self.memory = self.enterContext(patch("app.conversation.temporary.protected_memory", return_value=True))
        self.pool_safe = self.enterContext(patch("app.conversation.temporary.protected_inference", return_value=True))
        self.route = self.enterContext(patch("app.conversation.temporary.public_route", return_value="connection"))
        self.registry = TemporaryChats(options, self.attachments)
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
            for table in ("chats", "turns", "files", "turn_files", "audio_attachments", "transcription_jobs"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual([p.name for p in self.attachments.storage.root.iterdir()], [".lock"])
        self.assertEqual(app.state.conversations, {})

    def test_text_uses_local_inference_and_search_without_saved_history(self):
        self.assertEqual(self.client.get("/api/models").json()["temporary_chat"]["models"], ["local"])
        app.state.web_search = SimpleNamespace(market="NL")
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
        self.assertFalse(session.chat.messages or session.turns)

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
        self.offer_csv({"id": "search", "type": "function", "function": {
            "name": "web_search", "arguments": json.dumps({"query": "weather", "language": "nl"}),
        }})
        response = self.send(text="secret details from the chat")
        self.assertIn('"type": "done"', response.text)
        self.assertIn("Forecast", response.text)
        self.assertEqual(requests, [{"query": "weather lang:nl", "count": LIMITS.search_results}])
        self.assertIn("omit personal details", self.requests[0]["instructions"])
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
        self.assertEqual(session.chat.messages, [])
        asyncio.run(stop("partial answer"))
        self.assertEqual(len(session.chat.messages), 2)
        asyncio.run(stop("late answer", close=True))
        self.assertFalse(session.chat.messages or session.turns or session.operations)
        self.assert_empty_store()

    def test_confirmed_absence_rejects_a_late_post(self):
        reply_id = str(uuid4())
        self.assertEqual(self.post("status", headers={"X-Reply-Id": reply_id}).json()["turns"], [])
        self.assertIn("already complete", self.send(request_id=reply_id).text)
        self.assertFalse(self.requests)

    def test_rejects_remote_trace_audio_and_disabled_uploads_before_processing(self):
        self.assertEqual(self.send(model="remote").status_code, 403)
        self.assertEqual(self.send(attachment_id=str(uuid4())).status_code, 422)
        self.assertEqual(self.send(trace_pool=True).status_code, 422)
        self.assertEqual(self.post("messages?dev", json={}).status_code, 404)
        self.assertEqual(self.post("files", content=INPUT).status_code, 403)
        self.assertEqual(self.post("messages", content=b"secret").status_code, 422)
        self.assertEqual(self.requests, [])
        self.runner.inspect_csv.assert_not_awaited()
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

    def test_public_temporary_requires_verified_route_and_disclosure(self):
        path = "/api/temporary/start"
        headers = {"Host": "chat.example.test", "Origin": PUBLIC, "X-Forwarded-Proto": "https",
                   "CF-Ray": "example", "X-Temporary-Disclosure": "cloudflare"}
        self.assertEqual(self.client.post(path, headers=headers).status_code, 404)
        self.registry.options = self.registry.options.model_copy(update={"cloudflare_origin": PUBLIC})
        self.assertEqual(self.client.post(path, headers=headers).status_code, 404)
        self.registry.options = self.registry.options.model_copy(update={"verified_models": ["local"]})
        for missing in ("CF-Ray", "X-Forwarded-Proto", "X-Temporary-Disclosure"):
            short = {k: v for k, v in headers.items() if k != missing}
            status = 403 if missing == "X-Temporary-Disclosure" else 404
            self.assertEqual(self.client.post(path, headers=short).status_code, status)
        self.assertEqual(self.client.post(path, headers={**headers, "Origin": LOCAL}).status_code, 403)
        self.assertEqual(self.client.post(path, headers={**headers, "Host": "unverified.test"}).status_code, 403)
        self.assertEqual(self.client.post(path, headers={**headers, "X-Forwarded-Proto": "http"}).status_code, 404)
        self.assertNotIn("temporary_chat", self.client.get("/api/models", headers={"Host": "chat.example.test"}).json())
        self.assertEqual(self.client.post(path, headers=headers).status_code, 201)

    def test_public_temporary_is_text_only_and_bound_to_its_route(self):
        self.registry.options = self.registry.options.model_copy(update={
            "cloudflare_origin": PUBLIC, "verified_models": ["local"],
            "csv_upload": True, "create_csv": True, "python": True, "bash": True,
        })
        app.state.bash_enabled = True
        app.state.web_search = SimpleNamespace(market="NL")
        headers = {"Host": "chat.example.test", "Origin": PUBLIC, "X-Forwarded-Proto": "https",
                   "CF-Ray": "example", "X-Temporary-Disclosure": "cloudflare"}
        info = self.client.get("/api/models", headers=headers).json()["temporary_chat"]
        self.assertFalse(info["csv_upload"])
        self.assertEqual(info["models"], ["local"])
        key = self.client.post("/api/temporary/start", headers=headers).json()["key"]
        self.assertEqual(self.post("status", key=key).status_code, 404)
        self.assertEqual(self.post("status", headers=headers).status_code, 404)
        self.assertEqual(self.post("files", key=key, headers=headers, content=INPUT).status_code, 403)
        self.runner.inspect_csv.assert_not_awaited()
        self.assertEqual(self.post("download", key=key, headers=headers).status_code, 404)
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
        self.assertEqual(self.post("end", key=key, headers=headers).status_code, 204)
        self.assertEqual(self.post("status", key=key, headers=headers).status_code, 404)
        self.assert_empty_store()

    def enable_public(self):
        self.registry.options = self.registry.options.model_copy(update={
            "cloudflare_origin": PUBLIC, "verified_models": ["local"],
        })
        return {"Host": "chat.example.test", "Origin": PUBLIC, "X-Forwarded-Proto": "https",
                "CF-Ray": "example", "X-Temporary-Disclosure": "cloudflare"}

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

    def test_route_loss_and_replacement_close_only_public_sessions(self):
        headers = self.enable_public()
        for generation in (None, "new"):
            key = self.client.post("/api/temporary/start", headers=headers).json()["key"]
            session = self.registry.sessions[key]
            self.route.return_value = generation
            self.assertEqual(self.post("status", headers=headers, key=key).status_code, 404)
            self.assertTrue(session.closed)
            self.assertEqual(self.post("status").status_code, 200)
            if generation is None:
                self.assertNotIn("temporary_chat", self.client.get("/api/models", headers=headers).json())
                self.assertEqual(self.client.post("/api/temporary/start", headers=headers).status_code, 404)
                self.route.return_value = "restored"

    def test_worker_exit_keeps_both_routes_but_unprotected_live_worker_revokes_them(self):
        headers = self.enable_public()
        self.assertEqual(self.client.post("/api/temporary/start", headers=headers).status_code, 201)
        sessions = dict(self.registry.sessions)
        self.pool_safe.side_effect = protected_inference
        with (patch("os.readlink", return_value="/dev/null"),
              patch("resource.prlimit", return_value=(0, 0)) as core,
              patch("pathlib.Path.read_text") as read):
            read.side_effect = ["0", "1 2", "0", ""]
            self.assertTrue(self.registry.protected())
            read.side_effect = ["0", "1 2", "0", FileNotFoundError, "1", "0"]
            self.assertTrue(self.registry.protected())
            core.side_effect = [(0, 0), ProcessLookupError, (0, 0)]
            read.side_effect = ["0", "1 2", "0", "0", "1", "0"]
            self.assertTrue(self.registry.protected())
            self.assertEqual(self.registry.sessions, sessions)
            self.assertTrue(all(not session.closed for session in sessions.values()))
            core.side_effect = [(0, 0), (0, -1)]
            read.side_effect = ["0", "1 2", "0", "0"]
            self.assertFalse(self.registry.protected())
        self.assertTrue(all(session.closed for session in sessions.values()))
        self.assertFalse(self.registry.sessions)

    def test_guard_logs_state_changes_once_without_session_or_connection_ids(self):
        with self.assertLogs("app.conversation.temporary", level="INFO") as log:
            self.route.return_value = "secret-replacement"
            for _ in range(2):
                self.registry.protected()
            self.route.return_value = None
            for _ in range(2):
                self.registry.protected()
            self.pool_safe.return_value = False
            for _ in range(2):
                self.registry.protected()
            self.pool_safe.return_value = True
            self.registry.protected()
        self.assertEqual(len(log.output), 4)
        for secret in ("secret-replacement", self.key):
            self.assertNotIn(secret, " ".join(log.output))

    def test_guard_closes_sessions_without_a_new_request_and_preserves_saved_chats(self):
        chat = self.chat()
        headers = self.enable_public()
        self.assertEqual(self.client.post("/api/temporary/start", headers=headers).status_code, 201)
        sessions = list(self.registry.sessions.values())
        self.pool_safe.return_value = False

        async def run_check():
            job = asyncio.create_task(self.registry.run())
            await asyncio.sleep(0)
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

        asyncio.run(run_check())
        self.assertTrue(all(session.closed for session in sessions))
        self.assertFalse(self.registry.sessions)
        self.assertEqual(self.client.get(chat).status_code, 200)
        self.assertNotIn("temporary_chat", self.client.get("/api/models").json())
        self.pool_safe.return_value = True
        self.start()
        self.memory.return_value = False
        self.assertEqual(self.client.post("/api/temporary/start").status_code, 404)
        self.assertFalse(self.registry.sessions)

    def test_cloudflare_headers_never_grant_local_tools(self):
        for name in ("cf-ray", "cf-connecting-ip", "cf-visitor"):
            headers = {name: "test"}
            info = self.client.get("/api/models", headers=headers).json()
            self.assertNotIn("csv_attachments", info)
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

        async def transferring():
            with first.operation(write=False):
                self.assertEqual(self.client.post(path, headers=headers).status_code, 409)
                self.assertEqual(len(self.client.post(path).json()["choices"]), 1)

        asyncio.run(transferring())
        self.assertEqual(self.client.post(path, headers=headers).status_code, 201)
        self.assertEqual(self.post("status").status_code, 404)
        self.assertEqual(self.post("status", key=second).status_code, 200)
        self.assertEqual(len(self.registry.sessions), 2)

    def test_files_survive_repeated_download_and_capacity_failure_until_expiry(self):
        self.registry.options = self.registry.options.model_copy(update={"csv_upload": True, "python": True,
                                                                         "create_csv": True})
        headers = {"X-Upload-Name": "s%C3%A9cret.csv"}
        uploaded = self.post("files", headers=headers, content=INPUT)
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        self.assertEqual(uploaded.json()["name"], "sécret.csv")
        file_id = uploaded.json()["id"]
        files = {file_id: INPUT}
        with patch.object(self.runner, "inspect_csv", side_effect=self.verify_output):
            for _ in range(10):
                self.offer_csv()
                response = self.send(file_ids=[file_id])
                events = [json.loads(line) for line in response.text.splitlines()]
                self.assertEqual(events[-1], {"type": "done"}, events)
                result = next(event["file"] for event in events if event["type"] == "reply_file")
                files[result["id"]] = OUTPUT
        self.assertEqual(len(files), 11)
        self.assert_empty_store()
        with patch("app.conversation.temporary.LIMITS", LIMITS.model_copy(update={"temporary_content_bytes": 1})):
            self.assertIn("byte limit", self.send().text)
        other = self.start()
        for identity, data in files.items():
            headers = {"X-File-Id": identity}
            self.assertEqual(self.post("download", key=other, headers=headers).status_code, 404)
            for _ in range(2):
                self.assertEqual(self.post("download", headers=headers).content, data)
        self.assertEqual(self.post("messages", key=other, json={
            "model": "local", "request_id": str(uuid4()), "text": "x", "file_ids": [file_id],
        }).status_code, 404)
        session = self.registry.sessions[self.key]
        session.expires = 0
        self.assertEqual(self.post("download", headers=headers).status_code, 404)
        self.assertFalse(self.attachments.temporary_files or session.files.data or session.chat.messages)
        self.assert_empty_store()

    def test_twentieth_output_and_guest_byte_budget_across_sessions(self):
        self.registry.options = self.registry.options.model_copy(update={"create_csv": True})
        with patch.object(self.runner, "inspect_csv", side_effect=self.verify_output):
            for _ in range(20):
                self.offer_csv()
                self.assertIn("reply_file", self.send().text)
            self.offer_csv()
            response = self.send()
            self.assertIn("20 generated files", response.text)
            self.assertNotIn("reply_file", response.text)
            self.assertEqual(self.runner.run.await_count, 20)
            old_key = self.key
            self.key = self.start()
            limits = LIMITS.model_copy(update={"output_guest_bytes": 20 * len(OUTPUT) + LIMITS.csv_output_bytes - 1})
            with patch("app.attachments.service.LIMITS", limits):
                self.offer_csv()
                self.assertIn("byte limit for your chats", self.send().text)
                self.assertEqual(self.post("end", key=old_key).status_code, 204)
                self.offer_csv()
                self.assertIn("reply_file", self.send().text)
        self.assertEqual(len(self.attachments.temporary_files), 1)
        self.assert_empty_store()

    def test_stream_over_limit_does_not_commit_half_a_turn(self):
        limits = LIMITS.model_copy(update={"temporary_content_bytes": 200})
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "' + "é" * 100 +
                            '"}\nevent: response.completed\ndata: {}\n')
        with patch("app.conversation.temporary.LIMITS", limits):
            events = [json.loads(line) for line in self.send().text.splitlines()]
        self.assertEqual(events[-1]["code"], "temporary_limit")
        self.assertFalse(self.registry.sessions[self.key].chat.messages)
        self.assert_empty_store()

    def test_shared_guest_allowance_and_release(self):
        self.registry.options = self.registry.options.model_copy(update={"csv_upload": True, "python": True})
        saved = self.chat()
        with patch("app.attachments.service.LIMITS", LIMITS.model_copy(update={"csv_uploads_per_guest": 1})):
            self.assertEqual(self.post("files", headers={"X-Upload-Name": "one.csv"}, content=INPUT).status_code, 201)
            upload = lambda: self.client.post(saved + "/files", headers={"X-Upload-Name": "two.csv"}, content=INPUT)
            self.assertEqual(upload().status_code, 429)
            self.post("end")
            self.assertEqual(upload().status_code, 201)

    def test_end_revokes_before_cancelling_inflight_work(self):
        async def exercise():
            started = asyncio.Event()
            session = self.registry.sessions[self.key]

            async def write():
                with session.operation(write=True):
                    started.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(write())
            await started.wait()
            self.registry.end(self.key)
            self.assertIsNone(self.registry.find(session.owner, self.key))
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaises(PermissionError):
                session.files.publish("late.csv", INPUT)
            self.assertFalse(session.operations or session.writing)

        asyncio.run(exercise())


class LimitTests(unittest.TestCase):
    def test_memory_requires_all_protections_and_readable_cgroup(self):
        with patch("app.conversation.temporary.resource.getrlimit", return_value=(0, 0)) as core:
            for swap, mask, safe in (("0", "0", True), ("max", "0", False), ("0", "33", False)):
                with patch("pathlib.Path.read_text", side_effect=["0::/test", swap, mask]):
                    self.assertEqual(protected_memory(), safe)
            core.return_value = (0, -1)
            with patch("pathlib.Path.read_text", side_effect=["0::/test", "0", "0"]):
                self.assertFalse(protected_memory())
            with patch("pathlib.Path.read_text", side_effect=OSError):
                self.assertFalse(protected_memory())

    def test_route_proof_requires_root_freshness_and_matching_origin(self):
        with patch("app.conversation.temporary.ROUTE") as proof, patch(
            "app.conversation.temporary.clock_gettime", return_value=100,
        ):
            info = proof.lstat.return_value
            info.st_uid, info.st_mode = 0, 0o100644
            proof.read_text.return_value = f"{PUBLIC} session 100"
            self.assertEqual(public_route(PUBLIC), "session")
            self.assertIsNone(public_route(LOCAL))
            for invalid in ("garbage", f"{PUBLIC} session 101", f"{PUBLIC} session 0", f"{PUBLIC} session nan"):
                proof.read_text.return_value = invalid
                self.assertIsNone(public_route(PUBLIC))
            proof.read_text.return_value = f"{PUBLIC} session 100"
            for info.st_uid, info.st_mode in ((1, 0o100644), (0, 0o100666), (0, 0o120777)):
                self.assertIsNone(public_route(PUBLIC))
            proof.lstat.side_effect = FileNotFoundError
            self.assertIsNone(public_route(PUBLIC))

    def test_inference_requires_hibernation_masks_and_protected_workers(self):
        with patch("os.readlink", return_value="/dev/null") as link, patch(
            "app.conversation.temporary.resource.prlimit", return_value=(0, 0),
        ) as limits:
            for readings, expected in ((["0", "1 2", "0", "0"], True), (["0", ""], False),
                                       (["max"], False), (["0", "1 2", "0", "33"], False)):
                with patch("pathlib.Path.read_text", side_effect=readings):
                    self.assertEqual(protected_inference(), expected)
            limits.return_value = (0, -1)
            with patch("pathlib.Path.read_text", side_effect=["0", "1", "0"]):
                self.assertFalse(protected_inference())
            link.side_effect = FileNotFoundError
            self.assertFalse(protected_inference())

    def test_memoryless_workers_are_skipped_only_with_a_protected_live_worker(self):
        for reads, safe in (
            (["0", "1 2", "0", ""], True),
            (["0", "1 2", "", "0"], True),
            (["0", "1 2", "", ""], False),
            (["0", "1 2", "", "33"], False),
            (["0", "1 2", "0", " "], False),
        ):
            with (self.subTest(reads=reads), patch("os.readlink", return_value="/dev/null"),
                  patch("resource.prlimit", return_value=(0, 0)),
                  patch("pathlib.Path.read_text", side_effect=reads)):
                self.assertEqual(protected_inference(), safe)

    def test_inference_rejects_unreadable_or_unprotected_workers_after_rescan(self):
        for reads in (
            ["0", "1", FileNotFoundError, ""],
            ["0", "1", ProcessLookupError, "2", "33"],
            ["0", "1", FileNotFoundError, "1", FileNotFoundError],
            ["0", "1 2", "0", PermissionError],
        ):
            with (self.subTest(reads=reads), patch("os.readlink", return_value="/dev/null"),
                  patch("resource.prlimit", return_value=(0, 0)),
                  patch("pathlib.Path.read_text", side_effect=reads)):
                self.assertFalse(protected_inference())

    def test_configuration_rejects_unsafe_values(self):
        defaults = json.loads((CONFIG_DIR / "settings.json").read_text())
        self.assertFalse(any(defaults["temporary_chat"].values()))
        for updates in ({"temporary_public_sessions_total": LIMITS.temporary_sessions_total},
                        {"temporary_guard_s": 0}, {"temporary_route_max_age_s": 2}, {"message_chars": True}, {"temporary_idle_s": 0}, {"code_bytes": 4097},
                        {"voice_frame_bytes": 1000}, {"voice_frame_bytes": 2561}, {"csv_output_bytes": 16384},
                        {"csv_output_rows": 10000}, {"code_bytes": 512, "csv_output_bytes": 512},
                        {"csv_output_bytes": 100}, {"mp3_unclaimed_s": 0}, {"mp3_sweep_s": 0},
                        {"mp3_duration_ms": 7200001}, {"unknown": 2}, {"final_reply_reserve_s": 60}):
            with self.subTest(updates=updates), self.assertRaises(ValidationError):
                Limits.model_validate({**LIMITS.model_dump(), **updates})
