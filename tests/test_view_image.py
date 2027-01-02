import asyncio
from base64 import b64decode
import json
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4
import zlib

import httpx

from app.agent.history.compaction import _previous_size
from app.agent.history.render import model_history
from app.agent.temporary import TemporaryChats
from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.agent.tools.contract import ToolError
from app.chats.files import TemporaryFiles
from app.config import TemporaryChatOptions
from app.main import app
from app.upstreams.sandbox.client import ProgramResult
from app.upstreams.sandbox.files import Entry, HEADER, read_output
from app.upstreams.sandbox.image import MAX_IMAGE_BYTES, RGB_LIMIT, _png, decoder_ready
from test_chat_tools import ChatFixture, PUBLIC
from test_compaction import REFUSED
from test_tool_history import call, response


def view(key, path="/input/key.png"):
    return call(key, "view_image", path=path)


def pixels(rgb=b"abc"):
    return ProgramResult("", output=(Entry("output/rgb", b"\0\1\0\1" + rgb, 0),))


def images(request):
    return [m for m in request["messages"] if isinstance(m["content"], list)]


class ImageFixture(ChatFixture):
    bound = 576
    window = 32768

    def pool(self, request):
        result = super().pool(request)
        if request.url.path == "/v1/admin/models":
            data = result.json()
            for entry in data["models"]:
                entry["context_limit_tokens"] = self.window
                entry["capabilities"]["tool_image_tokens"] = self.bound
            return httpx.Response(200, json=data)
        return result


class ImageLoopTests(ImageFixture):
    def setUp(self):
        super().setUp()
        app.state.view_image = True
        self.path = self.chat()
        self.assertEqual(self.client.put(self.path + "/input/key.png", content=b"original").status_code, 200)
        self.runner.run.return_value = pixels()

    def send(self, *answers, headers=None):
        self.replies.extend(answers)
        result = self.client.post(self.path + "/messages?dev", json={"text": "Read the keys"}, headers=headers)
        self.assertEqual(result.status_code, 200, result.text)
        return [json.loads(line) for line in result.text.splitlines()]

    def saved(self, events):
        app.state.conversations.clear()
        return self.client.get(f"{self.path}/turns/{events[-1]['turn_id']}").json()

    def test_failed_image_finish_does_not_send_pixels_to_model(self):
        with patch("app.agent.tools.view_image.ViewImage.finish", side_effect=KeyError("internal")), \
                self.assertLogs("app.agent.tool_batch"):
            events = self.send(response(tool_calls=[view("c")]), response("OK"))
        self.assertEqual(events[-1]["type"], "done")
        self.assertTrue(any(e.get("status") == "failed" for e in events))
        self.assertFalse(images(self.requests[-1]))

    def test_receipt_only_in_saved_chat_traces_transcript_and_next_turn(self):
        self.set_settings(self.path, "full")
        self.runner.run.side_effect = [pixels(), ProgramResult("ok")]
        events = self.send(response(tool_calls=[view("c"), view("duplicate")], reasoning_text="checking"),
                           response(tool_calls=[call("b", "bash", command="ls")]), response("Done"))
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(self.runner.run.await_count, 2)
        task = self.runner.run.await_args_list[0].kwargs
        self.assertEqual(task["files"], (Entry("input/image", b"original", 0),))
        self.assertNotIn("key.png", task["code"])
        self.assertEqual(task["output_limit"], RGB_LIMIT)
        self.assertNotIn("chat_json", task)
        self.assertEqual(self.client.get(self.path + "/output/rgb").status_code, 404)
        for request in self.requests[1:]:
            item, = images(request)
            self.assertEqual(item["tool_call_id"], "c")
            receipt, image = item["content"]
            self.assertEqual(json.loads(receipt["text"])["image_calls_remaining"], 3)
            uri = image["image_url"]["url"]
            self.assertTrue(uri.startswith("data:image/png;base64,"))
            png = b64decode(uri.split(",")[1], validate=True)
            self.assertEqual(zlib.decompress(png[41:-16]), b"\0abc")
            self.assertEqual(request["decoding"]["max_tokens"], 4096)
            self.assertNotIn("mm_processor_kwargs", request)
        self.assertEqual(self.requests[1]["messages"][-3]["reasoning_content"], "checking")
        self.assertIn("one image", self.requests[1]["messages"][-1]["content"])
        saved = self.saved(events)
        meta = {"call_id": "c", "token_bound": self.bound}
        self.assertEqual([r.get("image") for r in saved["rounds"]], [None, meta, meta])
        self.assertEqual([e["exchange"]["metadata"].get("image") for e in events if e["type"] == "pool_trace"],
                         [None, meta, meta])
        self.assertEqual(json.loads(saved["messages"][2]["content"]), {
            "path": "/input/key.png", "outcome": "succeeded", "bytes": 8, "width": 1, "height": 1})
        self.send(response("More"))
        turn = next(iter(app.state.conversations.values())).turns[0]
        for mode in ("none", "minimal", "placeholder", "full", "auto"):
            self.assertFalse(any(isinstance(m["content"], list) for m in model_history([turn], mode)))
        self.assertIn("key.png", str(self.requests[-1]))
        for data in (events, saved, self.requests[-1], turn.to_json().encode()):
            self.assertNotIn("base64", str(data))
        self.assertEqual(self.runner.run.await_count, 2)

    def test_replace_then_clear_on_failure_and_budget(self):
        self.runner.run.side_effect = [pixels(), pixels(b"def"), pixels(), pixels()]
        calls = [view("a"), view("b"), view("c", "/input/missing"), view("d"), view("e")]
        events = self.send(*(response(tool_calls=[c]) for c in calls), response("Done"))
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual([[m["tool_call_id"] for m in images(r)] for r in self.requests],
                         [[], ["a"], ["b"], [], ["d"], []])
        self.assertEqual(self.runner.run.await_count, 3)
        self.assertIn("budget", self.requests[-1]["messages"][-1]["content"])

    def test_output_in_voice_and_reused_id_in_full_history(self):
        self.set_settings(self.path, "full")
        self.runner.run.side_effect = [ProgramResult("", output=(Entry("output/x", b"second", 0),)), pixels(), pixels()]
        self.send(response(tool_calls=[call("a", "bash", command="generate")]),
                  response(tool_calls=[view("c", "/output/x")]), response("Done"))
        self.assertEqual(self.runner.run.await_args.kwargs["files"][0].data, b"second")
        self.offer_calls(view("c"))
        [result] = self.voice_replies(self.path)
        self.assertEqual(result["type"], "done")
        self.assertEqual(images(self.requests[-1]), self.requests[-1]["messages"][-1:])
        self.assertEqual(self.client.get(self.path + "/output/x").content, b"second")

    def test_retry_reattaches_image_and_preserves_output_reserve(self):
        self.set_settings(self.path, "auto")
        self.send(response("A" * 8000))
        events = self.send(response(tool_calls=[view("c")]), REFUSED, response("Recovered"))
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(images(self.requests[-1]), images(self.requests[-2]))
        self.assertLess(len(self.requests[-1]["messages"]), len(self.requests[-2]["messages"]))
        turn = next(iter(app.state.conversations.values())).turns[-1]
        self.assertEqual(turn.rounds[1]["image"], turn.rounds[2]["image"])
        turn.rounds[-1]["metrics"] = {"engine_prompt_tokens": 4000, "engine_output_tokens": 100}
        self.assertIsNone(_previous_size(turn, 0))

    def test_auto_charges_the_bound_when_the_image_arrives(self):
        self.set_settings(self.path, "auto")
        self.bound = 26000
        self.send(response("A" * 14000))
        events = self.send(response(tool_calls=[view("c")]), response("Done"))
        self.assertEqual(events[-1]["type"], "done")
        self.assertIn("A" * 14000, str(self.requests[-2]["messages"]))
        self.assertNotIn("A" * 14000, str(self.requests[-1]["messages"]))
        self.assertTrue(images(self.requests[-1]))
        self.assertEqual(self.requests[-1]["decoding"]["max_tokens"], 4096)

    def test_image_too_large_for_the_remaining_context(self):
        events = self.send(response(tool_calls=[view("c")]), REFUSED)
        self.assertEqual(events[-1]["code"], "context_limit_exceeded")
        self.assertIn("image", events[-1]["message"])

    def test_temporary_chat_views_only_its_own_upload(self):
        registry = TemporaryChats(TemporaryChatOptions(enabled=True, bash_python=True))
        self.addCleanup(registry.close)
        app.state.temporary = registry
        start = self.client.post("/api/temporary/start")
        headers = {"X-Temporary-Key": start.json()["key"]}
        upload = self.client.put("/api/temporary/input", content=b"temporary",
                                 headers={**headers, "X-File-Path": "key.png"})
        self.assertEqual(upload.status_code, 200)
        self.replies.extend([response(tool_calls=[view("c")]), response("Done")])
        reply = self.client.post("/api/temporary/messages", headers=headers,
                                 json={"model": "local", "request_id": str(uuid4()), "text": "Read"})
        self.assertIn('"type": "done"', reply.text)
        self.assertTrue(images(self.requests[-1]))
        self.assertEqual(self.runner.run.await_args.kwargs["files"][0].data, b"temporary")
        self.assertNotIn("base64", reply.text)
        self.assertEqual(self.client.get(self.path + "/input/key.png").content, b"original")

    def test_denied_even_for_forged_calls(self):
        for self.bound in (None, True, 0, -1, 32768, "576"):
            self.assertEqual(self.send(response(tool_calls=[view("c")]))[-1]["type"], "error")
        self.bound = 576
        app.state.public_files = True
        denied = response(tool_calls=[view("blocked")])
        public = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}
        self.assertEqual(self.send(denied, headers=public)[-1]["type"], "error")
        for key, value in (("view_image", False), ("sandbox_pool", None)):
            with patch.dict(app.state._state, {key: value}):
                self.assertEqual(self.send(denied)[-1]["type"], "error")
        self.assertEqual(self.client.put(self.path + "/model", json={"model": "remote"}).status_code, 204)
        self.assertEqual(self.send(denied)[-1]["type"], "error")
        for request in self.requests:
            self.assertNotIn("view_image", [t["function"]["name"] for t in request.get("tools", [])])
        self.runner.run.assert_not_called()


class ImageBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owned = True
        self.files = TemporaryFiles({"input/a": Entry("input/a", b"original", 0)}, lambda: self.owned)
        self.runner = SimpleNamespace(available=True, run=AsyncMock(return_value=pixels()))
        self.handlers = select_reply_tools(None, owner="owner", runner=self.runner, files=self.files, view_image=True)
        self.viewer = self.handlers[-1]

    def prepare(self, path="/input/a"):
        return self.viewer.prepare(json.dumps({"path": path}), tool={"call_id": "id"}, users=None)

    async def test_bounds_before_socket_allocation_and_before_encoding(self):
        read = AsyncMock()
        with self.assertRaises(ValueError):
            await read_output(read, RGB_LIMIT + 5000, (), RGB_LIMIT)
        read.assert_not_awaited()
        read.return_value = HEADER.pack(10, RGB_LIMIT + 1, 0)
        with self.assertRaises(ValueError):
            await read_output(read, RGB_LIMIT + HEADER.size + 11, (), RGB_LIMIT)
        read.assert_awaited_once_with(HEADER.size)
        for raw in (None, b"", b"\0\1", b"\0\0\0\1", b"\0\1\0\1xx", b"\0\1\0\1xxxx",
                    struct.pack("!HH", 1, 1537) + b"x" * (1537 * 3)):
            with self.assertRaises(ValueError):
                _png(raw)

    async def test_preflight_invalid_path_oversize_and_invalid_result(self):
        self.assertTrue(await decoder_ready(self.runner))
        self.runner.run.return_value = ProgramResult("", output=(Entry("output/other", b"private", 0),))
        self.assertFalse(await decoder_ready(self.runner))
        self.runner.run.reset_mock()
        for path in ("/input/../output/a", "/chat.json"):
            with self.assertRaises(ToolError):
                self.prepare(path)
        self.files.entries["output/b"] = Entry("output/b", bytes(MAX_IMAGE_BYTES + 1), 0)
        with self.assertRaisesRegex(ToolError, "8 MiB"):
            await self.prepare("/output/b").run()
        self.runner.run.assert_not_called()
        with self.assertRaisesRegex(ToolError, "valid static"):
            await self.prepare().run()

    async def test_file_and_job_errors_are_distinct_from_format_errors(self):
        with patch.object(self.files, "read_file", side_effect=ValueError("Expected a file")):
            with self.assertRaisesRegex(ToolError, "Cannot read that chat file"):
                await self.prepare("/output/folder").run()
        self.runner.run.assert_not_called()
        self.runner.run.return_value = ProgramResult("", exit_code=None, stop_reason="deadline")
        with self.assertRaisesRegex(ToolError, "Image decoding stopped .*deadline"):
            await self.prepare().run()

    async def test_ownership_on_admission_and_after_decode(self):
        for before in (True, False):
            self.owned = True
            async def decode(*args, **kwargs):
                self.assertFalse(self.files.lock.locked())
                self.owned = not before
                kwargs["on_admitted"]()
                self.owned = False
                return pixels()
            self.runner.run.side_effect = decode
            with self.assertRaises(ToolError):
                await self.prepare().run()
            self.assertIsNone(self.viewer.image)

    async def test_lost_ownership_before_next_request(self):
        class FakePool:
            async def stream_reply(pool, messages, **options):
                self.assertNotIn("tool_image", options)
                yield [view("image", "/input/a")]

        chat = Conversation(model="local")
        stream = chat.reply(FakePool(), "Read", handlers=self.handlers,
                            controls={"context_limit_tokens": 32768, "tool_image_tokens": 576})
        async for event in stream:
            if event["type"] == "model_round" and event["round"] == 2:
                self.owned = False
        self.assertEqual(event["type"], "error")
        self.assertIsNone(self.viewer.image)

    async def test_stop_while_queued_and_after_delivery(self):
        class FakePool:
            async def stream_reply(pool, messages, **options):
                if "tool_image" in options:
                    yield "Seen"
                else:
                    yield [view("image", "/input/a")]

        queued, cancelled = asyncio.Event(), asyncio.Event()

        async def hold(*args, **kwargs):
            queued.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        chat = Conversation(model="local")
        for stop in ("waiting", "delta"):
            self.runner.run.side_effect = hold if stop == "waiting" else None
            stream = chat.reply(FakePool(), "Read", handlers=self.handlers,
                                controls={"context_limit_tokens": 32768, "tool_image_tokens": 576})
            async for event in stream:
                if event.get("status") == stop or event["type"] == stop:
                    break
            else:
                self.fail("Expected stop point")
            if stop == "waiting":
                await asyncio.wait_for(queued.wait(), 1)
            await stream.aclose()
            self.assertTrue(cancelled.is_set())
            self.assertIsNone(self.viewer.image)
            self.assertFalse(self.files.lock.locked())
