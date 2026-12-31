import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.agent import prompts
from app.agent.history.render import model_history, turn_history
from app.agent.temporary import TemporaryChats
from app.agent.tools.web_search import SearchResult, WebSearch
from app.api.access import GUEST_COOKIE
from app.api.temporary import TemporaryDownload
from app.chats.store import ChatStore
from app.config import CONFIG_DIR, LIMITS, Limits, TemporaryChatOptions
from app.main import app
from app.upstreams.sandbox.client import ProgramResult
from app.upstreams.sandbox.files import Entry
from test_chat_tools import ChatFixture, LOCAL, PUBLIC


class TemporaryChatTests(ChatFixture):
    def setUp(self):
        super().setUp()
        options = TemporaryChatOptions(enabled=True, bash_python=False)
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
        self.assertFalse((self.store.path.parent / "files").exists())
        self.assertEqual(self.client.get("/api/conversations").json(), [])
        with self.store._connect() as db:
            for table in ("chats", "turns"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(app.state.conversations, {})

    def upload(self, name, data=b"", *, key=None, **headers):
        response = self.client.put("/api/temporary/input", content=data, headers={
            "X-Temporary-Key": key or self.key, "X-File-Path": quote(name), **headers,
        })
        self.assertIn("no-store", response.headers["cache-control"])
        return response

    def download(self, name, *, key=None, **headers):
        return self.post("output", key=key, headers={"X-File-Path": quote(name), **headers})

    def test_files_cross_tools_and_turns_only_in_the_current_session(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        other = self.start()
        session = self.registry.sessions[self.key]
        data = b"\x00\xffopaque"
        name = "café + A.bin"
        self.assertEqual(self.upload("cafe\u0301 + A.bin", data).json(), {"name": name})
        self.assertEqual(self.upload(name, b"other").status_code, 409)
        self.assertEqual(self.upload(name, b"other", key=other).status_code, 200)
        self.assertEqual(session.used, 0)
        self.assertEqual(self.send(uploads=["absent"]).status_code, 422)
        self.assertFalse(self.requests)
        target = "nested/é + totals.bin"
        output = (Entry("output/nested", None, 123), Entry("output/" + target, data, 456))
        self.runner.run.side_effect = [
            ProgramResult("", output=output, exit_code=1), ProgramResult("", files_error="quota"),
            ProgramResult("", output=()),
        ]
        python = {"id": "p", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}}
        bash = {"id": "b", "type": "function", "function": {"name": "bash", "arguments": '{"command":"ls"}'}}
        self.offer_calls(bash, python)
        self.assertIn('"type": "done"', self.send(uploads=[name, name]).text)
        self.assertEqual(session.chat.turns[0].uploads, [name])
        self.assertIn(session.chat.turns[0].created_at, self.requests[0]["messages"][0]["content"])
        first, second = self.runner.run.await_args_list
        source, = first.kwargs["files"]
        self.assertEqual((source.path, source.data), ("input/" + name, data))
        self.assertEqual(second.kwargs["files"], (source, *output))
        for request in self.requests:
            self.assertEqual(json.dumps(request["messages"], ensure_ascii=False).count("/input/" + name), 1)
        result = self.download(target)
        self.assertEqual(result.content, data)
        self.assertIn(quote("é + totals.bin"), result.headers["content-disposition"])
        self.assertEqual(result.headers["x-content-type-options"], "nosniff")
        for bad in ("nested", "../input/" + name, "/nested/é", "nested//é"):
            self.assertEqual(self.download(bad).status_code, 404)
        self.assertEqual(self.download(target, key=other).status_code, 404)
        self.assertEqual(self.upload(name, b"new", **{"X-Replace-File": "true"}).status_code, 200)
        self.offer_calls(python)
        self.assertIn('"type": "done"', self.send(text="Clear").text)
        self.assertNotIn("Files uploaded", json.dumps(self.requests[-1]))
        self.assertEqual(self.runner.run.await_args.kwargs["files"][0].data, b"new")
        self.assertEqual(self.runner.run.await_args.kwargs["files"][1:], output)
        self.assertEqual(self.download(target).status_code, 404)
        self.assertEqual(self.post("end").status_code, 204)
        self.assertFalse(session.files)
        self.assertEqual(self.registry.sessions[other].files["input/" + name].data, b"other")
        self.assert_empty_store()

    def test_file_endpoints_require_local_tools_and_current_credentials(self):
        for transfer in (self.upload, self.download):
            self.assertEqual(transfer("x").status_code, 403)
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        headers = self.enable_public()
        public = self.client.post("/api/temporary/start", headers=headers).json()
        self.assertNotIn("files", public)
        _, token = self.store.create_guest()
        for transfer in (self.upload, self.download):
            self.assertEqual(transfer("x", key="wrong").status_code, 404)
            self.assertEqual(transfer("x", key=public["key"], **headers).status_code, 403)
            self.assertEqual(transfer("x", Cookie=f"{GUEST_COOKIE}={token}").status_code, 404)
            self.assertEqual(transfer("x", Via="proxy").status_code, 404)
            self.assertEqual(transfer("x", Origin=PUBLIC).status_code, 403)
            with patch.object(app.state, "sandbox_pool", None):
                self.assertEqual(transfer("x").status_code, 403)
        self.assertEqual(self.upload("sub/name").status_code, 422)
        self.assertEqual(self.upload("x", **{"X-File-Path": "%ff"}).status_code, 422)
        self.assertEqual(self.upload("x", **{"X-File-Path": "%252e%252e%252fother"}).status_code, 422)
        session = self.registry.sessions[self.key]
        self.assertEqual(self.upload("x").status_code, 200)
        session.expires = 0
        self.assertEqual(self.upload("x").status_code, 404)
        self.assertFalse(session.files)
        self.assert_empty_store()

    def test_temporary_limits_include_existing_outputs_and_allow_full_replacement(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        session = self.registry.sessions[self.key]
        session.files["output/file"] = Entry("output/file", b"xx", 123)
        replace = {"X-Replace-File": "true"}
        with patch("app.chats.files.MAX_BYTES", 5), patch("app.chats.files.MAX_ENTRIES", 2):
            self.assertEqual(self.upload("x", b"abc").status_code, 200)
            self.assertEqual(self.upload("x", b"123", **replace).status_code, 200)
            self.assertEqual(self.upload("x", b"abcd", **replace).status_code, 413)
            self.assertEqual(self.upload("y").status_code, 413)
            self.assertEqual(session.files["input/x"].data, b"123")
            self.assertEqual(self.download("file").content, b"xx")
        choice = session.replacement
        self.start()
        self.assertEqual(self.client.post("/api/temporary/start", headers={"X-Replace-Session": choice}).status_code, 201)
        self.assertFalse(session.files)
        self.assert_empty_store()

    def test_only_one_upload_can_stage_and_end_revokes_it(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        session = self.registry.sessions[self.key]
        self.assertEqual(self.upload("keep", b"old").status_code, 200)

        async def exercise():
            arrived = asyncio.Event()

            async def waiting():
                yield b"new"
                arrived.set()
                await asyncio.Event().wait()

            headers = {"Origin": LOCAL, "Cookie": self.client.headers["Cookie"], "X-Temporary-Key": self.key,
                       "X-File-Path": "keep", "X-Replace-File": "true"}
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 52100))
            async with httpx.AsyncClient(transport=transport, base_url=LOCAL, headers=headers) as client:
                for end in (False, True):
                    arrived.clear()
                    request = asyncio.create_task(client.put("/api/temporary/input", content=waiting()))
                    await asyncio.wait_for(arrived.wait(), 2)
                    self.assertEqual((await client.put("/api/temporary/input", content=b"late")).status_code, 423)
                    self.assertEqual((await client.post("/api/temporary/messages", json={})).status_code, 409)
                    self.assertEqual((await client.post("/api/temporary/output")).status_code, 423)
                    self.assertEqual(session.files["input/keep"].data, b"old")
                    if end:
                        self.assertEqual((await client.post("/api/temporary/end")).status_code, 204)
                        self.assertEqual((await request).status_code, 404)
                    else:
                        request.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await request
                        self.assertFalse(session.writing)

        asyncio.run(exercise())
        self.assertFalse(session.files)
        self.assert_empty_store()

    def test_end_stops_a_slow_download_before_releasing_the_session(self):
        session = self.registry.sessions[self.key]
        session.files["output/x"] = Entry("output/x", b"a" * 140000, 1)

        async def exercise():
            arrived = asyncio.Event()
            chunks = []

            async def send(message):
                if message["type"] == "http.response.body":
                    chunks.append(len(message["body"]))
                    arrived.set()
                    await asyncio.Event().wait()

            download = TemporaryDownload(session, session.files["output/x"].data, "x")
            task = asyncio.create_task(download({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send))
            await asyncio.wait_for(arrived.wait(), 2)
            self.assertTrue(session.writing)
            self.registry.end(self.key)
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(chunks, [65536])

        asyncio.run(exercise())
        self.assertFalse(session.writing or session.files)
        self.assert_empty_store()

    def test_guest_expiry_during_a_call_cannot_publish_outputs(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        session = self.registry.sessions[self.key]
        self.assertEqual(self.upload("x", b"input").status_code, 200)

        async def expire(*args, **kwargs):
            kwargs["on_admitted"]()
            with self.store._connect() as db:
                db.execute("UPDATE guests SET expires_at = 0 WHERE id = ?", (session.owner,))
            return ProgramResult("", output=(Entry("output/late", b"late", 1),))

        self.runner.run.side_effect = expire
        self.offer_calls({"id": "p", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}})
        self.send()
        self.runner.run.assert_awaited_once()
        self.assertEqual(set(session.files), {"input/x"})
        self.assertEqual(self.download("late").status_code, 404)
        self.assert_empty_store()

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
        key = str(uuid4())
        response = self.send(text="secret details from the chat", request_id=key)
        self.assertIn('"type": "done"', response.text)
        self.assertIn("Forecast", response.text)
        recovered = self.post("status", headers={"X-Reply-Id": key})
        [row] = recovered.json()["turns"][0]["tool_activity"]
        self.assertEqual(row["query"], "weather lang:nl")
        self.assertEqual(row["sources"], [{"number": 1, "title": "Forecast", "url": "https://example.test/forecast"}])
        self.assertNotIn("Sunny", response.text + recovered.text)
        session = self.registry.sessions[self.key]
        self.assertEqual(session.chat.next_source, 2)
        [turn] = session.chat.turns
        reserve = json.dumps({"request_id": key, "state": "unconfirmed", "files": "unknown"}, separators=(",", ":"))
        self.assertEqual(session.used, len((reserve + turn.to_json()).encode()))
        self.assertNotIn("transcript_access", turn.record())
        self.assertTrue(all("transcript" not in step for step in turn.rounds))
        self.assertNotIn("activity", turn.rounds[0])
        self.assertEqual(requests, [{"query": "weather lang:nl", "count": LIMITS.search_results}])
        self.assertEqual(self.requests[0]["instructions"],
                         prompts.DEFAULT_ASSISTANT_INSTRUCTIONS + prompts.WEB_SEARCH_INSTRUCTIONS)
        self.assertIn("without personal details", self.requests[0]["tools"][0]["function"]["description"])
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
                        self.assertEqual(turn["status"], "interrupted")
                        self.assertEqual(turn["assistant"], partial)
                    else:
                        self.assertEqual(result["turns"], [])
                        self.assertEqual(result["state"], "stopped")

        session = self.registry.sessions[self.key]
        asyncio.run(stop(""))
        self.assertEqual(model_history(session.chat.turns, "none"), [])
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

    def test_web_fetch_is_local_and_saves_only_in_this_tab(self):
        headers = self.enable_public()
        app.state.public_files = True
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        app.state.web_fetch = AsyncMock()
        app.state.web_fetch.get.return_value = ({"status": "ok", "hops": [], "media_type": "text/plain"}, b"data")
        url = "https://example.org/data"
        download = {"id": "d", "type": "function", "function": {
            "name": "web_fetch", "arguments": json.dumps({"url": url, "save_as": "/output/x"}),
        }}
        self.offer_calls(download)
        self.assertIn('"type": "done"', self.send(text=url).text)
        self.assertEqual(self.download("x").content, b"data")
        guest = self.client.post("/api/temporary/start", headers=headers).json()["key"]
        self.offer_calls(download)
        result = self.post("messages", key=guest, headers=headers, json={
            "request_id": str(uuid4()), "model": "local", "text": url,
        })
        self.assertIn("unavailable tool", result.text)
        self.assertNotIn("web_fetch", str(self.requests[-1]["tools"]))
        app.state.web_fetch.get.assert_awaited_once()
        self.assert_empty_store()

    def test_public_temporary_files_stay_in_memory_and_never_renew_saved_chats(self):
        headers = self.enable_public()
        app.state.public_files = True
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at = 2100000000")
        start = self.client.post("/api/temporary/start", headers=headers)
        key = start.json()["key"]
        self.assertTrue(start.json()["files"])
        upload = self.upload("same", b"secret", key=key, **headers)
        self.assertEqual(upload.status_code, 200)
        self.assertEqual(self.upload("local", key=key).status_code, 404)
        self.offer_calls({"id": "p", "type": "function",
                          "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}})
        self.runner.run.return_value = ProgramResult("", output=(Entry("output/x", b"result", 0),))
        message = self.post("messages", key=key, headers=headers, json={
            "request_id": str(uuid4()), "model": "local", "text": "test", "uploads": ["same"],
        })
        self.assertIn('"type": "done"', message.text)
        self.assertTrue(self.runner.run.await_args.kwargs["public"])
        self.assertEqual(self.runner.run.await_args.kwargs["files"][0].data, b"secret")
        download = self.download("x", key=key, **headers)
        self.assertEqual(download.content, b"result")
        for response in (start, upload, download, message):
            self.assertNotIn("set-cookie", response.headers)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT expires_at FROM guests").fetchone()[0], 2100000000)
        self.assert_empty_store()

    def test_public_temporary_without_file_opt_in_is_text_only_and_bound_to_its_route(self):
        self.registry.options = self.registry.options.model_copy(update={
            "public_origin": PUBLIC, "verified_models": ["local"],
            "bash_python": True,
        })
        app.state.web_search = WebSearch(None)
        headers = {"Host": "chat.example.test", "Origin": PUBLIC, "X-Forwarded-Proto": "https",
                   "X-Temporary-Disclosure": "accepted"}
        info = self.client.get("/api/models", headers=headers).json()["temporary_chat"]
        self.assertEqual(set(info), {"models", "default_model", "idle_s"})
        self.assertEqual(info["default_model"], "local")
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
        self.assertEqual(payload["instructions"],
                         prompts.DEFAULT_ASSISTANT_INSTRUCTIONS + prompts.WEB_SEARCH_INSTRUCTIONS)
        call = {"id": "p", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}}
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
        with patch("app.agent.temporary.LIMITS", limit), closing(TestClient(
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

    def test_streaming_reply_keeps_temporary_chat_active_until_it_goes_idle(self):
        async def slow_reply(*args, **kwargs):
            for _ in range(3):
                clock.return_value += LIMITS.temporary_idle_s / 2
                self.registry.sweep()
                yield "OK "

        with patch("app.agent.temporary.monotonic", return_value=0) as clock, \
                patch.object(app.state.llm_pool, "stream_reply", slow_reply):
            self.assertIn('"type": "done"', self.send().text)
            self.assertEqual(self.registry.sessions[self.key].expires, clock.return_value + LIMITS.temporary_idle_s)
            clock.return_value += LIMITS.temporary_idle_s
            self.registry.sweep()
            self.assertNotIn(self.key, self.registry.sessions)

    def test_expiry_runs_without_requests_and_keeps_other_sessions(self):
        headers = self.enable_public()
        key = self.client.post("/api/temporary/start", headers=headers).json()["key"]
        expired = self.registry.sessions[key]
        expired.expires = 0

        async def sweep_once():
            with patch("app.agent.temporary.asyncio.sleep", side_effect=[None, asyncio.CancelledError]) as sleep:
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
        with patch("app.api.access.LOOPBACK_PORT", 9707), closing(TestClient(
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

    def test_temporary_bash_requires_both_server_and_session_access(self):
        for enabled, available in ((False, True), (True, False), (True, True)):
            with self.subTest(enabled=enabled, available=available):
                self.registry.options = self.registry.options.model_copy(update={"bash_python": enabled})
                app.state.sandbox_pool = self.runner if available else None
                expected = ["bash"] if enabled and available else []
                self.replies.append('event: response.output_text.delta\ndata: {"delta": "answer"}\n'
                                    'event: response.completed\ndata: {}\n')
                self.assertIn('"type": "done"', self.send().text)
                payload = self.requests[-1]
                self.assertEqual([t["function"]["name"] for t in payload.get("tools", [])], expected)
                extra = prompts.CHAT_FILE_INSTRUCTIONS if expected else ""
                self.assertEqual(payload["instructions"], prompts.DEFAULT_ASSISTANT_INSTRUCTIONS + extra)
        self.assert_empty_store()

    def test_local_execution_tools_use_the_temporary_guest_and_leave_no_history(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        self.offer_calls(
            {"id": "p", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}},
            {"id": "b", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 2"}'}},
        )
        request_id = str(uuid4())
        self.assertIn('"type": "done"', self.send(request_id=request_id).text)
        self.assertEqual([tool["function"]["name"] for tool in self.requests[0]["tools"]], ["bash"])
        owner = self.registry.sessions[self.key].owner
        self.assertEqual([call.kwargs["fairness_key"] for call in self.runner.run.await_args_list], [owner, owner])
        self.assertEqual(model_history(self.registry.sessions[self.key].chat.turns, "none"), [
            {"role": "user", "content": "secret"},
            {"role": "assistant", "content": "Result."},
        ])
        [turn] = self.post("status", headers={"X-Reply-Id": request_id}).json()["turns"]
        self.assertNotIn("tool_outcomes", turn)
        self.assertEqual(turn["assistant"], "Result.")
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "OK"}\nevent: response.completed\ndata: {}\n')
        with patch("app.agent.tool_loop.TOOL_HISTORY_MODE", "minimal"):
            self.assertIn('"type": "done"', self.send(text="Explain.").text)
            self.assertFalse(self.requests[-1]["allow_remote"])
            self.assertEqual(self.requests[-1]["messages"][1], {
                "role": "assistant", "content": "[Tools used: bash (succeeded), bash (succeeded)]\n\nResult.",
            })
            session = self.registry.sessions[self.key]
            self.assertEqual(self.post("end").status_code, 204)
            self.assertFalse(session.chat.turns or session.turns)
        self.assert_empty_store()

    @patch("app.agent.tool_loop.SANDBOX_CHAT_JSON", False)
    def test_structured_history_stays_in_temporary_session_and_is_removed_on_close(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        call = {"id": "p", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}}
        for mode, result in (("placeholder", "[Tool succeeded. Result omitted.]"), ("full", '{"stdout": "2\\n", "stderr": "", "exit_code": 0}')):
            with self.subTest(mode=mode), patch("app.agent.tool_loop.TOOL_HISTORY_MODE", mode):
                session = self.registry.sessions[self.key]
                request_id = str(uuid4())
                self.offer_calls(call)
                self.assertIn('"type": "done"', self.send(request_id=request_id).text)
                status = self.post("status", headers={"X-Reply-Id": request_id})
                self.assertNotRegex(status.text, "tool_calls|rounds|stdout|print")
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

    def test_none_charges_the_full_record_and_reasoning_once_and_can_replay_full(self):
        session = self.registry.sessions[self.key]
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        call = {"id": "p", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}}
        key = str(uuid4())
        self.replies.extend([
            'event: response.reasoning_text.delta\ndata: {"delta":"é"}\n'
            'event: response.completed\ndata: ' + json.dumps({"reasoning_text": "é", "tool_calls": [call]}) + '\n',
            'event: response.output_text.delta\ndata: {"delta":"OK"}\n'
            'event: response.completed\ndata: {"reasoning_text":"回答"}\n',
        ])
        with patch("app.agent.tool_loop.TOOL_HISTORY_MODE", "none"):
            self.assertIn('"type": "done"', self.send(request_id=key).text)
        [turn] = session.chat.turns
        reserve = json.dumps({"request_id": key, "state": "unconfirmed", "files": "unknown"}, separators=(",", ":"))
        self.assertEqual(session.used, len((reserve + turn.to_json()).encode()))
        self.assertEqual([step["reasoning"]["head"] for step in turn.rounds], ["é", "回答"])
        self.assertNotIn("回答", repr(session.outcome(key)))
        self.assertEqual(turn_history(turn, "full")[1:3], [
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "p", "content": '{"stdout": "2\\n", "stderr": "", "exit_code": 0}'},
        ])
        self.assert_empty_store()

    def test_truncated_reasoning_charges_omitted_bytes_including_incomplete_characters(self):
        session = self.registry.sessions[self.key]
        key = str(uuid4())
        text = "a" * 32767 + "🐈" + "b" * 32766
        self.replies.append(
            'event: response.reasoning_text.delta\ndata: ' + json.dumps({"delta": text}) + '\n'
            'event: response.output_text.delta\ndata: {"delta":"OK"}\n'
            'event: response.completed\ndata: ' + json.dumps({"reasoning_text": text}) + '\n'
        )
        self.assertIn('"type": "done"', self.send(request_id=key).text)
        [turn] = session.chat.turns
        self.assertTrue(turn.reasoning_truncated)
        self.assertNotIn("🐈", turn.to_json())
        reserve = json.dumps({"request_id": key, "state": "unconfirmed", "files": "unknown"}, separators=(",", ":"))
        self.assertEqual(session.used, len((reserve + turn.to_json()).encode()) + 4)
        self.assert_empty_store()

    def test_limit_on_tool_result_reports_files_published_before_the_limit(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        request_id = str(uuid4())
        self.runner.run.return_value = ProgramResult("x" * 2048, output=(Entry("output/x", b"report", 1),))
        self.offer_calls({"id": "p", "type": "function",
                          "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}})
        limits = LIMITS.model_copy(update={"temporary_content_bytes": 1024})
        with patch("app.agent.temporary.LIMITS", limits):
            event = json.loads(self.send(request_id=request_id).text.splitlines()[-1])
        self.assertEqual((event["code"], event["files"]), ("temporary_limit", "changed"))
        status = self.post("status", headers={"X-Reply-Id": request_id}).json()
        self.assertEqual((status["state"], status["files"]), ("unsaved", "changed"))
        self.assertFalse(self.registry.sessions[self.key].chat.turns)
        self.assertEqual(self.registry.sessions[self.key].files["output/x"].data, b"report")

    def test_search_over_limit_reports_a_later_call_that_already_saved_its_output(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        session = self.registry.sessions[self.key]
        request_id = str(uuid4())
        self.runner.run.return_value = ProgramResult("", output=(Entry("output/x", b"report", 1),))

        async def search(request):
            async with asyncio.timeout(2):
                while "output/x" not in session.files:
                    await asyncio.sleep(0)
            return [SearchResult("Result", "https://example.test/", "x" * 2048)]

        app.state.web_search = WebSearch(None)
        app.state.web_search.search = search
        self.offer_calls(
            {"id": "s", "type": "function", "function": {
                "name": "web_search", "arguments": '{"query":"weather","language":"en"}',
            }},
            {"id": "p", "type": "function", "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}},
        )
        limits = LIMITS.model_copy(update={"temporary_content_bytes": 1024})
        with patch("app.agent.temporary.LIMITS", limits):
            event = json.loads(self.send(request_id=request_id).text.splitlines()[-1])
        self.assertEqual(session.files["output/x"].data, b"report")
        self.assertEqual((event["code"], event["files"]), ("temporary_limit", "changed"))
        status = self.post("status", headers={"X-Reply-Id": request_id}).json()
        self.assertEqual((status["state"], status["files"]), ("unsaved", "changed"))
        self.assertFalse(session.chat.turns)

    def test_terminal_limit_preserves_published_files_and_prevents_replay(self):
        self.registry.options = self.registry.options.model_copy(update={"bash_python": True})
        session = self.registry.sessions[self.key]
        request_id = str(uuid4())
        self.runner.run.return_value = ProgramResult("", output=(Entry("output/x", b"report", 1),))
        self.offer_calls({"id": "p", "type": "function",
                          "function": {"name": "bash", "arguments": '{"command":"python3 -c \'print(2)\'"}'}})

        def fill_before_save(turn):
            session.used = LIMITS.temporary_content_bytes
            session.save_turn(turn)

        with patch.object(session.chat, "save_turn", fill_before_save):
            terminal = json.loads(self.send(request_id=request_id).text.splitlines()[-1])
        self.assertEqual(terminal["code"], "temporary_limit")
        self.assertTrue(terminal["unsaved"])
        self.assertEqual(terminal["files"], "changed")
        status = self.post("status", headers={"X-Reply-Id": request_id}).json()
        self.assertEqual((status["state"], status["turns"], status["files"]), ("unsaved", [], "changed"))
        self.assertFalse(session.chat.turns)
        self.assertIn("already complete", self.send(request_id=request_id).text)
        self.runner.run.assert_awaited_once()
        self.assertEqual(session.files["output/x"].data, b"report")
        self.assert_empty_store()

    def test_stream_over_limit_does_not_commit_half_a_turn(self):
        limits = LIMITS.model_copy(update={"temporary_content_bytes": 200})
        self.replies.append('event: response.output_text.delta\ndata: {"delta": "' + "é" * 100 +
                            '"}\nevent: response.completed\ndata: {}\n')
        with patch("app.agent.temporary.LIMITS", limits):
            request_id = str(uuid4())
            events = [json.loads(line) for line in self.send(request_id=request_id).text.splitlines()]
        self.assertEqual(events[-1]["code"], "temporary_limit")
        self.assertEqual(events[-1]["files"], "unchanged")
        result = self.post("status", headers={"X-Reply-Id": request_id}).json()
        self.assertEqual((result["state"], result["files"]), ("unsaved", "unchanged"))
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
    def test_public_files_require_an_opt_in_and_loopback_model_pool_and_startup_expires_chats(self):
        settings = json.loads((CONFIG_DIR / "settings.json").read_text())
        for enabled, pool, expected in (("", "127.0.0.1", "0"), ("1", "pool.example.test", "0"),
                                        ("1", "127.0.0.1", "1")):
            with self.subTest(enabled=enabled, pool=pool), TemporaryDirectory() as root:
                database = Path(root) / "chats.sqlite3"
                store = ChatStore(database)
                store.create_chat(None, str(uuid4()), "local")
                with store._connect() as db:
                    db.execute("UPDATE guests SET expires_at = 0")
                with (patch.dict(app.state._state), patch.dict(os.environ, {
                        "OMNICHAT_CHAT_DB": str(database), "OMNICHAT_LLM_POOL_URL": f"http://{pool}:9999",
                        "OMNICHAT_PUBLIC_ORIGIN": PUBLIC, "OMNICHAT_PUBLIC_FILES": enabled, "OMNICHAT_BASH_PYTHON": "1",
                      }), patch("app.main.load_deepseek_key", return_value=""),
                      patch("app.main.load_settings", return_value=settings), patch("app.main.SandboxPool.configured"),
                      TestClient(app, base_url=LOCAL, client=("127.0.0.1", 52000)) as client):
                    page = client.get("/", headers={"Host": "chat.example.test", "X-Forwarded-Proto": "https"})
                    self.assertIn(f'data-files="{expected}"', page.text)
                    with store._connect() as db:
                        self.assertIsNone(db.execute("SELECT id FROM guests").fetchone())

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
                        {"total_file_bytes": 0}, {"public_guest_file_bytes": -1},
                        {"local_file_reserve_bytes": -1}, {"local_file_reserve_bytes": LIMITS.total_file_bytes},
                        {"download_timeout_s": 0},
                        {"message_chars": True}, {"temporary_idle_s": 0}, {"code_bytes": 20_481},
                        {"voice_frame_bytes": 1000}, {"voice_frame_bytes": 2561}, {"message_timeout_s": 0},
                        {"unknown": 2}, {"code_timeout_s": 0}):
            with self.subTest(updates=updates), self.assertRaises(ValidationError):
                Limits.model_validate({**LIMITS.model_dump(), **updates})
