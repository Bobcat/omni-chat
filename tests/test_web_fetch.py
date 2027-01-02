import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
import threading
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from app.agent.tool_loop import Conversation, _ReplyContext
from app.agent.tools.available import select_reply_tools
from app.agent.tools.contract import ToolError
from app.agent.tools.web_fetch import user_turn
from app.agent.tools.web_search import SearchResult, WebSearch
from app.api.access import GUEST_COOKIE
from app.chats.files import TemporaryFiles
from app.chats.store import ChatStore
from app.chats.turns import ChatTurn
from app.main import app
from app.upstreams.web_fetch import client as web_fetch
from app.upstreams.sandbox.client import ProgramResult
from app.upstreams.sandbox.files import Entry
from test_chat_tools import ChatFixture, PUBLIC


PAGE = "https://example.org/page"
IMAGE = "https://images.example.org/front.jpg"
HOPS = [{"host": "example.org", "peer": "93.184.216.34", "scheme": "https", "status": 200}]
BINARY = b"col\nfoo"


def call(key, name="web_fetch", **arguments):
    return {"id": key, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


async def fetch(owner, url, fetch_id):
    return {"status": "ok", "hops": HOPS, "media_type": "text/csv"}, BINARY


class WebToolsTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.fetch = app.state.web_fetch = SimpleNamespace(get=AsyncMock(side_effect=fetch))

    def search(self, images):
        self.searches = []

        def results(request):
            self.searches.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [
                {"title": "Article", "url": PAGE + str(i), "summary": "Text", "image": image}
                for i, image in enumerate(images)
            ]})

        client = httpx.AsyncClient(base_url="https://search.test", transport=httpx.MockTransport(results))
        self.addCleanup(asyncio.run, client.aclose())
        app.state.web_search = WebSearch(client)

    def send(self, chat, text=PAGE, **headers):
        response = self.client.post(chat + "/messages?dev", json={"text": text}, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        return [json.loads(line) for line in response.text.splitlines()]

    def more(self, *calls):
        self.offer_calls(*calls)
        self.replies.pop()

    def tool(self, key):
        return json.loads(next(m["content"] for m in self.requests[-1]["messages"]
                               if m.get("tool_call_id") == key))

    def test_invalid_unicode_in_query_does_not_break_the_stream(self):
        self.search([])
        chat = self.chat()
        self.more(call("s", "web_search", query="bad\ud83d", language="en"))
        events = self.send(chat)
        self.assertEqual(events[-1]["type"], "error")
        self.assertFalse(self.searches)
        app.state.conversations.clear()
        turn, = self.client.get(chat).json()["turns"]
        self.assertEqual(turn["user"], PAGE)
        self.assertEqual(turn["tool_activity"][0]["status"], "failed")

    def test_invalid_unicode_in_results_preserves_text_but_never_changes_urls(self):
        hits = [{"title": "Bad URL", "summary": "skip", "url": PAGE + "\ud83d"},
                {"title": "A\ud83d", "summary": "B\udc00 🌍", "url": PAGE}]
        self.search([])
        app.state.web_search.client.post = AsyncMock(return_value=httpx.Response(
            200, request=httpx.Request("POST", "https://search.test"), content=json.dumps({"results": hits})))
        chat = self.chat()
        self.offer_calls(call("s", "web_search", query="🌍", language="en"))
        self.assertEqual(self.send(chat)[-1]["type"], "done")
        hit, = self.tool("s")["results"]
        self.assertEqual((hit["title"], hit["summary"], hit["url"]), ("A�", "B� 🌍", PAGE))
        app.state.conversations.clear()
        turn, = self.client.get(chat).json()["turns"]
        self.assertEqual(turn["tool_activity"][0]["sources"][0]["title"], "A�")

    def test_partial_failed_search_does_not_authorize_fetch(self):
        self.search([])
        app.state.web_search.search = AsyncMock(return_value=[SearchResult("A", IMAGE, "First"), None])
        self.more(call("s", "web_search", query="two results", language="en"))
        self.offer_calls(call("f", source=1, save_as="/output/a.jpg"))
        with self.assertLogs("app.agent.tool_batch"):
            events = self.send(self.chat())
        self.assertEqual(events[-1]["type"], "done")
        self.assertIn("error", self.tool("s"))
        self.assertIn("error", self.tool("f"))
        self.fetch.get.assert_not_awaited()

    def test_direct_without_search_provenance_reopen_and_no_diagnostics_in_snapshot(self):
        chat = self.chat()
        link = PAGE + "?q=12#note"
        self.offer_calls(call("direct", url=link, save_as="/output/a.csv"))
        events = self.send(chat, "Read <" + link + ">.")
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(self.fetch.get.await_args.args[1], PAGE + "?q=12")
        self.assertEqual(self.tool("direct")["source"], 1)
        self.assertEqual(self.tool("direct")["media_type"], "text/csv")
        source = [{"number": 1, "url": PAGE + "?q=12", "title": "example.org"}]
        self.assertEqual(next(e["sources"] for e in events if "sources" in e), source)
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        turn, = self.store.turns(owner, chat.split("/")[-1])
        diagnostic = turn.tool_outcomes[0]["fetch"]
        self.assertEqual(diagnostic["user_turn"], 1)
        self.assertEqual(diagnostic["hops"], HOPS)
        self.assertEqual(diagnostic["fetch_id"], self.fetch.get.await_args.args[-1])
        self.assertRegex(diagnostic["fetch_id"], "^[a-f0-9]{32}$")
        record = json.dumps(self.requests)
        self.assertNotIn("93.184.", record)
        self.assertNotIn(diagnostic["fetch_id"], record)
        self.assertIn("fetch_id", turn.to_json())
        app.state.conversations.clear()
        [restored] = self.client.get(chat).json()["turns"]
        self.assertEqual(restored["tool_activity"][0]["sources"], source)
        self.offer_calls(call("prior", url=link, save_as="/output/b.csv"),
                         call("stale", source=1, save_as="/output/c.csv"))
        self.send(chat, "Read it again")
        self.assertEqual(self.tool("prior")["source"], 2)
        self.assertIn("error", self.tool("stale"))
        self.assertEqual(self.fetch.get.await_count, 2)

    def test_images_original_only_search_and_direct_share_numbers_in_request_order(self):
        self.search([{"originurl": IMAGE, "image_alt": "Keyboard", "url": "https://proxy.test/1"},
                     {"url": "https://proxy.test/2", "thumbnail_url": "https://proxy.test/3"}])
        chat = self.chat()
        self.more(call("s", "web_search", type="image", query="TI-57", language="en"),
                  call("stale", source=1, save_as="/output/stale.jpg"),
                  call("direct", url=PAGE, save_as="/output/page.html"))
        self.offer_calls(call("download", source=1, save_as="/output/a.jpg"),
                         call("absent", source=2, save_as="/output/b.jpg"))
        events = self.send(chat)
        self.assertEqual(self.searches, [{"query": "TI-57 lang:en", "type": "text_to_image",
                                         "count": 5, "need_content": False}])
        self.assertEqual([r["original_available"] for r in self.tool("s")["results"]], [True, False])
        self.assertEqual(self.tool("s")["results"][0]["summary"], "Keyboard")
        self.assertNotIn("proxy.test", repr(self.requests))
        self.assertNotIn(IMAGE, repr(self.requests))
        self.assertEqual([args.args[1] for args in self.fetch.get.await_args_list], [PAGE, IMAGE])
        self.assertIn("error", self.tool("stale"))
        self.assertIn("error", self.tool("absent"))
        self.assertEqual(self.tool("direct")["source"], 3)
        self.assertEqual(self.tool("download")["source"], 1)
        self.assertTrue(any("file_changes" in e for e in events))
        self.assertEqual(events[-1]["files"], "changed")
        turn = next(iter(app.state.conversations.values())).turns[-1]
        origin = turn.tool_outcomes[3]["fetch"]
        self.assertEqual((origin["search_call_id"], origin["source"]), ("s", 1))
        self.assertEqual([s["number"] for e in turn.tool_activity for s in e.get("sources", [])], [1, 2, 3])

    def test_broken_original_has_no_page_or_proxy_fallback(self):
        self.search([{"originurl": IMAGE, "url": "https://proxy.test/1"}])
        self.fetch.get.side_effect = [({"hops": HOPS, "status": "http"}, b"")]
        self.more(call("s", "web_search", type="image", query="TI-57", language="en"))
        self.offer_calls(call("save", source=1, save_as="/output/a"))
        self.send(self.chat())
        self.assertEqual([args.args[1] for args in self.fetch.get.await_args_list], [IMAGE])
        self.assertIn("error", self.tool("save"))

    def test_cannot_follow_page_or_guess_url_and_refusals_spend_budget(self):
        link = "https://example.org/injected"
        html = f'<a href="{link}">More</a>'
        self.fetch.get.side_effect = [({"status": "ok", "hops": HOPS, "media_type": "text/html"}, html.encode())]
        self.runner.run.return_value = ProgramResult(html)
        self.more(call("read", url=PAGE, save_as="/output/page"))
        self.more(call("inspect", "bash", command="cat /output/page"))
        self.offer_calls(call("page", url=link, save_as="/output/a"),
                         call("partial", url=PAGE[:-1], save_as="/output/b"),
                         call("extra", url=PAGE + "?id=42", save_as="/output/c"),
                         call("over", url=PAGE, save_as="/output/d"))
        self.send(self.chat())
        entry, = self.runner.run.await_args.kwargs["files"]
        self.assertEqual((entry.path, entry.data), ("output/page", html.encode()))
        self.assertIn(link, self.tool("inspect")["stdout"])
        self.fetch.get.assert_awaited_once()
        for key in ("page", "partial", "extra", "over"):
            self.assertIn("error", self.tool(key))
        self.assertIn("budget", self.tool("over")["error"])

    def test_unencrypted_empty_file_and_failures_do_not_leak_details(self):
        http = "http://example.org"
        hops = [dict(HOPS[0], scheme="http")]
        self.fetch.get.side_effect = [
            ({"status": "ok", "media_type": "text/plain", "hops": hops}, b""), OSError("private details"),
        ]
        self.offer_calls(call("empty", url=http, save_as="/output/empty"),
                         call("broken", url=http, save_as="/output/other"))
        events = self.send(self.chat(), http)
        self.assertTrue(self.tool("empty")["unencrypted"])
        self.assertEqual(self.tool("empty")["bytes"], 0)
        self.assertIn("error", self.tool("broken"))
        self.assertNotIn("private details", repr((events, self.requests)))

    def test_public_and_remote_keep_text_search_only_including_voice(self):
        self.search([])
        app.state.public_files = True
        chat = self.chat()
        for headers in ({"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}, {}):
            if not headers:
                self.assertEqual(self.client.put(chat + "/model", json={"model": "remote"}).status_code, 204)
            self.offer_calls(call("search", "web_search", type="image", query="TI-57", language="en"))
            self.send(chat, **headers)
            self.assertIn("error", self.tool("search"))
            self.more(call("denied", url=PAGE, save_as="/output/page"))
            self.assertEqual(self.send(chat, **headers)[-1]["type"], "error")
            self.more(call("voice", url=PAGE, save_as="/output/page"))
            [error] = self.voice_replies(chat, headers=headers)
            self.assertEqual(error["type"], "error")
        for request in self.requests:
            tools = {t["function"]["name"]: t["function"] for t in request["tools"]}
            self.assertNotIn("web_fetch", tools)
            self.assertNotIn("type", tools["web_search"]["parameters"]["properties"])
        self.assertFalse(self.searches)
        self.fetch.get.assert_not_awaited()

    def test_no_file_access_omits_fetch_including_voice(self):
        app.state.sandbox_pool = None
        self.search([{}])
        chat = self.chat()
        self.more(call("forged", url=PAGE, save_as="/output/file"))
        self.assertEqual(self.send(chat)[-1]["type"], "error")
        self.more(call("forged", source=1, save_as="/output/file"))
        [error] = self.voice_replies(chat)
        self.assertEqual(error["type"], "error")
        for request in self.requests:
            self.assertEqual([t["function"]["name"] for t in request["tools"]], ["web_search"])
        self.fetch.get.assert_not_awaited()

    def test_voice_saves_original_html_for_bash_without_inlining_it(self):
        self.search([{}])
        html = b'<script>hidden</script><p>test</p>' + b'x' * 9000
        self.fetch.get.side_effect = [({"hops": HOPS, "status": "ok", "media_type": "text/html"}, html)]
        self.more(call("search", "web_search", query="TI-57", language="en"))
        self.more(call("save", source=1, save_as="/output/page.html"))
        self.offer_calls(call("check", "bash", command="wc -c /output/page.html"))
        [done] = self.voice_replies(self.chat())
        self.assertEqual(done["type"], "done")
        self.assertEqual(self.fetch.get.await_args.args[1], PAGE + "0")
        self.assertEqual(self.tool("save")["source"], 1)
        self.assertNotIn("hidden", repr(self.requests))
        entry, = self.runner.run.await_args.kwargs["files"]
        self.assertEqual((entry.path, entry.data), ("output/page.html", html))

    def test_save_as_required_before_contacting_service(self):
        self.offer_calls(call("missing", url=PAGE), call("null", url=PAGE, save_as=None))
        self.send(self.chat())
        tool = next(t["function"] for t in self.requests[0]["tools"] if t["function"]["name"] == "web_fetch")
        self.assertIn("save_as", tool["parameters"]["required"])
        for key in ("missing", "null"):
            self.assertIn("save_as", self.tool(key)["error"])
        self.fetch.get.assert_not_awaited()

    def test_saved_csv_reaches_next_bash_and_collision_preserves_it(self):
        chat = self.chat()
        self.more(call("save", url=PAGE, save_as="/output/data.csv"))
        self.more(call("again", url=PAGE, save_as="/output/data.csv"))
        self.offer_calls(call("read", "bash", command="cat /output/data.csv"))
        self.send(chat)
        self.assertIn("exists", self.tool("again")["error"])
        entry, = self.runner.run.await_args.kwargs["files"]
        self.assertEqual((entry.path, entry.data), ("output/data.csv", BINARY))


class FetchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = ChatStore(self.root / "chats.sqlite3")
        self.chat = str(uuid4())
        self.owner, _ = self.store.create_chat(None, self.chat, "local")
        self.files = self.store.files_for(self.owner, self.chat)
        self.client = SimpleNamespace(get=AsyncMock(side_effect=fetch))

    def download(self, name="data", files=None):
        handler, = select_reply_tools(None, owner=self.owner, fetch=self.client, files=files or self.files)
        return handler.prepare(json.dumps({"url": PAGE, "save_as": "/output/" + name}),
                               tool={}, users=lambda: [(1, PAGE)])

    def test_literal_urls_use_the_latest_visible_original_user_turn(self):
        def turn(text, status="completed"):
            return ChatTurn([{"role": "user", "content": text}, {"role": "assistant", "content": PAGE}],
                            "local", status=status)

        conversation = Conversation([turn(PAGE), turn(PAGE + "/hidden"), turn(PAGE, "failed"), turn(PAGE)])
        context = _ReplyContext(conversation, turn("Hello"), {}, None)
        context.turn.placeholder_from = 3
        context.selection = {"positions": [0]}
        self.assertEqual(user_turn(PAGE, context.visible_users), 4)
        context.turn.placeholder_from = 4
        self.assertEqual(user_turn(PAGE, context.visible_users), 1)
        context.selection = None
        with self.assertRaises(ToolError):
            user_turn(PAGE, context.visible_users)
        for word in (PAGE + "s", PAGE + "?s=1", PAGE + "#fragment", "prefix" + PAGE, "https://a.org/?" + PAGE):
            with self.assertRaises(ToolError):
                user_turn(PAGE, lambda: [(1, word)])

    async def test_invalid_inputs_never_reach_socket(self):
        for name in ("../input/file", "../x", "/x", "a%00b", "x\n"):
            with self.assertRaises(ToolError):
                self.download(name)
        self.client.get.assert_not_awaited()

    async def test_download_takes_lock_after_fetch_preserving_parallel_bash(self):
        start, release = asyncio.Event(), asyncio.Event()

        async def late(*args):
            start.set()
            await release.wait()
            return await fetch(*args)

        self.client.get.side_effect = late
        task = asyncio.create_task(self.download().run())
        await start.wait()
        runner = SimpleNamespace(available=True, run=AsyncMock(return_value=ProgramResult(
            "", output=(Entry("output/other", b"bash", 0),))))
        bash, = select_reply_tools(None, owner=self.owner, files=self.files, runner=runner)
        await asyncio.wait_for(bash.prepare('{"command":"echo hi"}').run(), 2)
        release.set()
        await task
        self.assertEqual({e.path: e.data for e in await self.files.load()},
                         {"output/other": b"bash", "output/data": BINARY})

    async def test_lock_wait_stop_and_late_result_after_deletion(self):
        async with self.files.lock:
            task = asyncio.create_task(self.download().run())
            await asyncio.sleep(0)
            self.client.get.assert_awaited_once()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            task = asyncio.create_task(self.download().run())
            await asyncio.sleep(0)
            self.assertTrue(self.store.delete_chat(self.owner, self.chat))
        with self.assertRaises(ToolError):
            await task
        self.assertFalse((self.root / "files" / self.chat).exists())

    async def test_cancellation_after_commit_starts_waits_for_atomic_publication(self):
        started, release = threading.Event(), threading.Event()
        save = self.files._save

        def pause(*args):
            started.set()
            self.assertTrue(release.wait(5))
            save(*args)

        self.files._save = pause
        prepared = self.download()
        task = asyncio.create_task(prepared.run())
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        task.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(prepared.publication, "unknown")
        self.assertEqual((await self.files.load())[0].data, BINARY)

    async def test_publication_checks_limits_and_rejects_collisions_atomically(self):
        results = await asyncio.gather(self.download().run(), self.download().run(), return_exceptions=True)
        self.assertEqual(sum(isinstance(item, ToolError) for item in results), 1)
        before = await self.files.load()
        with patch("app.chats.files.LIMITS", SimpleNamespace(total_file_bytes=len(BINARY))):
            with self.assertRaises(ToolError):
                await self.download("second").run()
        self.assertEqual(await self.files.load(), before)
        temporary = TemporaryFiles({before[0].path: before[0]}, lambda: True)
        with patch("app.upstreams.sandbox.files.MAX_BYTES", len(BINARY)):
            with self.assertRaises(ToolError):
                await self.download("second", temporary).run()
        self.assertEqual(await temporary.load(), before)


class SocketTests(unittest.TestCase):
    def test_check_path_ownership_group_and_file_types(self):
        folder = SimpleNamespace(st_uid=0, st_gid=1000, st_mode=0o040750)
        listener = SimpleNamespace(st_uid=0, st_gid=1000, st_mode=0o140660)
        self.enterContext(patch.object(web_fetch.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=1000)))
        with patch.object(Path, "lstat", side_effect=[folder, listener]):
            web_fetch.verify_socket()
        for field in (dict(st_uid=1), dict(st_gid=1), dict(st_mode=0o100660), dict(st_mode=0o140666)):
            with patch.object(Path, "lstat", side_effect=[folder, SimpleNamespace(**(vars(listener) | field))]):
                with self.assertRaises(PermissionError):
                    web_fetch.verify_socket()
        folder.st_mode = 0o040770
        with patch.object(Path, "lstat", return_value=folder), self.assertRaises(PermissionError):
            web_fetch.verify_socket()


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(web_fetch, "verify_socket"))
        self.client = web_fetch.FetchClient()
        self.connected = []

    def request(self, owner="guest"):
        return self.client.get(owner, PAGE, "a" * 32)

    @asynccontextmanager
    async def connect(self, path, *, uid, pid):
        self.assertEqual((uid, pid), (0, 1))
        peer, server = socket.socketpair()
        with peer, server:
            peer.setblocking(False)
            self.connected.append(peer)
            if self.response is not None:
                server.sendall(self.response)
                server.shutdown(socket.SHUT_WR)
            yield peer
            peer.shutdown(socket.SHUT_WR)
            server.setblocking(False)
            request = await web_fetch.ipc.receive(server, max_bytes=8192)
            self.assertEqual(request, {"v": 2, "fetch_id": "a" * 32, "url": PAGE})
            self.assertEqual(server.recv(1), b"")

    def serve(self, data=None, **edits):
        self.response = None
        if data is not None:
            header = {"v": 2, "fetch_id": "a" * 32, "hops": HOPS, "media_type": "text/plain",
                      "status": "ok", "size": len(data)}
            wire = json.dumps(header | edits).encode()
            self.response = len(wire).to_bytes(4, "big") + wire + data

    async def test_unexpected_peer_receives_no_request(self):
        with TemporaryDirectory() as root, socket.socket(socket.AF_UNIX) as server:
            path = Path(root) / "socket"
            server.bind(str(path))
            server.listen()
            server.settimeout(1)
            with patch.object(web_fetch, "SOCKET", path), self.assertRaises(PermissionError):
                await self.request()
            peer, _ = server.accept()
            with peer:
                self.assertEqual(peer.recv(1), b"")

    async def test_stop_closes_pending_requests(self):
        self.enterContext(patch.object(web_fetch.ipc, "connect", self.connect))
        self.serve()
        tasks = [asyncio.create_task(self.request("a")) for _ in range(2)]
        await asyncio.sleep(0)
        with self.assertRaises(BlockingIOError):
            await self.request("a")
        tasks += [asyncio.create_task(self.request("b")) for _ in range(2)]
        await asyncio.sleep(0)
        with self.assertRaises(BlockingIOError):
            await self.request("c")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual([s.fileno() for s in self.connected], [-1] * 4)
        self.assertFalse(self.client.active)

    async def test_refuse_malformed_headers_short_or_extra_bytes_keep_arbitrary_body(self):
        self.enterContext(patch.object(web_fetch.ipc, "connect", self.connect))
        for edit in (dict(fetch_id="b" * 32), dict(v=True), dict(hops=HOPS * 5), dict(size=1),
                     dict(size=3), dict(size=web_fetch.MAX_BYTES + 1), dict(v=1), dict(truncated=False),
                     dict(status="some private error"), dict(media_type="invalid"),
                     dict(hops=[dict(HOPS[0], peer="invalid")]), dict(title="Page")):
            self.serve(b"ok", **edit)
            with self.assertRaises(ValueError):
                await self.request()
        for data in (b"", b"\xff", b"x" * 8001):
            self.serve(data)
            self.assertEqual((await self.request())[1], data)
