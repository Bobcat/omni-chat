import asyncio
import gc
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from app.agent import tool_loop
from app.agent.history.render import model_history
from app.agent.temporary import Session
from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.chats.files import TemporaryFiles
from app.chats.store import ChatStore
from app.chats.turns import ChatTurn, TurnReasoning
from app.upstreams.sandbox.client import SandboxError
from app.upstreams.sandbox.files import Entry
from test_tool_history import BASH, MODE, PYTHON, SEARCH


def records():
    question = {"role": "user", "content": 'Is "één" hier?\n🐈'}
    search = {"number": 17, "title": "Café", "url": "https://example.test/", "summary": "Details"}
    result = json.dumps({"results": [search]}, ensure_ascii=False)
    first = ChatTurn([
        question,
        {"role": "assistant", "content": "", "tool_calls": [SEARCH, PYTHON]},
        {"role": "tool", "tool_call_id": "s", "content": result},
        {"role": "tool", "tool_call_id": "p", "content": '{"stdout":"a\\nb","truncated":true}'},
        {"role": "assistant", "content": "Ja [17]."},
    ], "first", uploads=["café.txt"], thinking="low", mode="none", rounds=[
        {"number": 1, "assistant_message": 1, "status": "completed", "finish_reason": "tool_calls",
         "metrics": {"engine_prompt_tokens": 23}, "tools": [
             {"call_id": "s", "name": "web_search", "query": "private lang:en", "outcome": "succeeded", "run_ms": 8},
             {"call_id": "p", "name": "bash", "outcome": "succeeded", "truncated": True, "wait_ms": 0},
         ]},
        {"number": 2, "assistant_message": 4, "status": "completed", "finish_reason": "length"},
    ])
    reasoning = TurnReasoning()
    reasoning.add(first.rounds[0], "α" * 32768 + "hidden" + "🐈" * 8192)
    reasoning.finish(first)
    second = ChatTurn([question], "second", mode="minimal", status="failed", error_code="model_error",
                      rounds=[{"number": 1, "status": "failed"}])
    third = ChatTurn([question, {"role": "assistant", "content": "Half", "tool_calls": [PYTHON]}],
                     "second", mode="full", status="interrupted", rounds=[
                         {"number": 1, "status": "interrupted", "assistant_message": 1,
                          "tools": [{"call_id": "p", "name": "bash"}]},
                     ])
    return [first, second, third]


class ChatJSONTests(unittest.TestCase):
    def test_same_document_from_sqlite_and_temporary_memory_in_every_mode(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "chat.sqlite"
        store = ChatStore(path)
        owner, _ = store.create_chat(None, "chat", "first")
        temp = Session(owner)
        turns = records()
        original = [turn.to_json() for turn in turns]
        for i, turn in enumerate(turns):
            turn.request_id = f"internal-{i}"
            turn.public = True
            store.attempt(owner, "chat", turn.request_id, public=True)
            store.save_turn(owner, "chat", turn)
            temp.chat._commit(ChatTurn(**json.loads(turn.to_json()), request_id=turn.request_id))
        temp.files["input/café.txt"] = Entry("input/café.txt", b"private upload", 1)
        self.assertEqual(ChatStore(path).turns("other", "chat"), [])
        for history in (ChatStore(path).turns(owner, "chat"), temp.chat.turns):
            for mode in ("none", "minimal", "placeholder", "full", "auto"):
                with self.subTest(mode=mode):
                    model_history(history, mode)
                    self.assertEqual([t.to_json() for t in history], original)
            for i, turn in enumerate(history):
                item = json.loads(original[i])
                self.assertEqual(json.loads(turn.to_json(pretty=True)), item)
                self.assertEqual(json.loads(turn.to_json()), item)
                self.assertNotIn("id", item)
                self.assertNotIn("request_id", item)
                self.assertNotIn("public", item)
                self.assertNotIn("transcript_access", item)
                self.assertTrue(all("transcript" not in step for step in item["rounds"]))
                self.assertNotIn("answer_truncated", item)
        for secret in ("private upload", "internal-", "hidden"):
            self.assertNotIn(secret, "".join(original))
        first, failed, stopped = map(json.loads, original)
        self.assertTrue(first["reasoning_truncated"])
        self.assertTrue(first["rounds"][0]["tools"][1]["truncated"])
        self.assertEqual([m["tool_call_id"] for m in first["messages"] if m["role"] == "tool"], ["s", "p"])
        self.assertEqual(json.loads(first["messages"][2]["content"])["results"][0]["number"], 17)
        self.assertEqual(first["messages"][1]["tool_calls"][1], PYTHON)
        self.assertEqual(failed["rounds"], [{"number": 1, "status": "failed"}])
        self.assertEqual(failed["error_code"], "model_error")
        self.assertNotIn("outcome", stopped["rounds"][0]["tools"][0])


class SandboxPayloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(tool_loop, "TOOL_HISTORY_MODE", "none"))
        self.files = TemporaryFiles({}, lambda: True)

    async def ask(self, run):
        runner = Mock(available=True, run=run)
        handlers = select_reply_tools(None, owner="guest", runner=runner, files=self.files)
        chat = Conversation(records(), model="local")
        async for event in chat.reply(self, "next", handlers=handlers):
            pass
        self.assertEqual(event["type"], "done")
        return chat.turns[-1]

    async def test_failed_calls_release_file_bytes_before_the_next_round(self):
        released = []

        class Payload(bytes):
            def __del__(self):
                released.append(self.decode())

        async def load():
            return (Entry("input/test", Payload(b"files"), 0),)

        async def fail(*args, on_admitted, **kwargs):
            on_admitted()
            if kwargs["code"].startswith("python3"):
                raise SandboxError("Disconnected", reason="disconnect")
            raise TimeoutError

        async def stream(messages, *, round_details, **kwargs):
            number = round_details["number"]
            self.assertCountEqual(released, ["files"] * (number - 1))
            if number <= 2:
                yield [PYTHON if number == 1 else BASH]
            else:
                yield "OK"

        if gc.isenabled():
            gc.disable()
            self.addCleanup(gc.enable)
        with (
            patch.object(self.files, "load", load),
            patch.object(self, "stream_reply", stream),
        ):
            turn = await self.ask(fail)
        self.assertEqual([tool["outcome"] for tool in turn.tool_outcomes], ["failed", "failed"])
        self.assertCountEqual(released, ["files"] * 2)

    async def stream_reply(self, messages, **kwargs):
        yield [BASH]

    async def test_cancellation_releases_the_lock(self):
        started = asyncio.Event()
        async def hold(*args, on_admitted, **kwargs):
            on_admitted()
            started.set()
            await asyncio.Event().wait()

        pending = asyncio.create_task(self.ask(hold))
        await asyncio.wait_for(started.wait(), 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertFalse(self.files.lock.locked())
