import asyncio
import gc
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from app import prompts
from app.conversation import controller
from app.conversation.controller import Conversation
from app.conversation.model import ChatJSON, ChatTurn, TurnReasoning
from app.conversation.store import ChatStore
from app.conversation.temporary import Session
from app.conversation.tool_selection import select_reply_tools
from app.files import TemporaryFiles
from app.tools.web_search import WebSearch
from app.upstreams.sandbox.client import MAX_CHAT_BYTES, ProgramResult, SandboxError
from app.upstreams.sandbox.files import Entry
from evals.eval_chat_json import CASES, HINT, NOTICE, PATH, fixture, trial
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
             {"call_id": "p", "name": "run_python", "outcome": "succeeded", "truncated": True, "wait_ms": 0},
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
                          "tools": [{"call_id": "p", "name": "run_python"}]},
                     ])
    return [first, second, third]


class ChatJSONTests(unittest.TestCase):
    def test_same_document_from_sqlite_and_temporary_memory_in_every_mode(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "chat.sqlite"
        store = ChatStore(path)
        owner, _ = store.create_chat(None, "chat", "first")
        temp = Session(owner)
        turns = records()
        original = ChatJSON(turns).render()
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
                with self.subTest(mode=mode), patch(MODE, mode):
                    Conversation(history)._model_history(mode)
                    self.assertEqual(ChatJSON(history).render(), original)
            for i, turn in enumerate(history):
                item = json.loads(original)["turns"][i]
                self.assertEqual(json.loads(turn.to_json(pretty=True)), item)
                self.assertEqual(json.loads(turn.to_json()), item)
                self.assertNotIn("id", item)
                self.assertNotIn("request_id", item)
                self.assertNotIn("public", item)
                self.assertNotIn("transcript_access", item)
                self.assertTrue(all("transcript" not in step for step in item["rounds"]))
                self.assertNotIn("answer_truncated", item)
        self.assertNotIn(b"private upload", original)
        self.assertNotIn(b"internal-", original)
        self.assertNotIn(b"hidden", original)
        self.assertEqual(original, json.dumps(json.loads(original), ensure_ascii=False, indent=1).encode())
        self.assertEqual(sum("één" in line for line in original.decode().splitlines()), 3)
        first, failed, stopped = json.loads(original)["turns"]
        self.assertTrue(first["reasoning_truncated"])
        self.assertTrue(first["rounds"][0]["tools"][1]["truncated"])
        self.assertEqual([m["tool_call_id"] for m in first["messages"] if m["role"] == "tool"], ["s", "p"])
        self.assertEqual(json.loads(first["messages"][2]["content"])["results"][0]["number"], 17)
        self.assertEqual(first["messages"][1]["tool_calls"][1], PYTHON)
        self.assertEqual(failed["rounds"], [{"number": 1, "status": "failed"}])
        self.assertEqual(failed["error_code"], "model_error")
        self.assertNotIn("outcome", stopped["rounds"][0]["tools"][0])

    def test_history_encoded_once_and_each_snapshot_ends_at_its_round_boundary(self):
        history = records()
        active = ChatTurn([{"role": "user", "content": "Next"}], "new")
        with patch.object(history[0], "record", wraps=history[0].record) as encode:
            writer = ChatJSON(history)
            first = writer.render(active)
            active.messages.extend(history[0].messages[1:4])
            active.rounds.append(history[0].rounds[0])
            second = writer.render(active)
            self.assertEqual(writer.render(active), second)
            encode.assert_called_once_with()
        self.assertEqual(writer.render(), ChatJSON(history).render())
        before, after = (json.loads(data)["turns"] for data in (first, second))
        self.assertEqual(before[:-1], after[:-1])
        self.assertEqual(len(before[-1]["messages"]), 1)
        self.assertEqual(before[-1]["rounds"], [])
        self.assertEqual(after[-1], {**active.record(), "status": "in_progress"})
        self.assertEqual(active.status, "completed")

    def test_encoded_limit_includes_formatting_and_never_returns_partial_json(self):
        empty = ChatJSON([]).render()
        self.assertEqual(empty, b'{\n "turns": []\n}')
        self.assertIsNone(ChatJSON([], limit=len(empty) - 1).render())
        turn = ChatTurn([{"role": "user", "content": "ü" * 512}], "local")
        limit = 8 << 20
        history = [turn] * 400
        active = ChatTurn([{"role": "user", "content": "🐈"}], "local")
        writer = ChatJSON(history, limit=limit)
        active.messages[0]["content"] += "x" * (limit - len(writer.render(active)))
        self.assertEqual(len(writer.render(active)), limit)
        active.messages[0]["content"] += "a"
        self.assertIsNone(writer.render(active))
        self.assertEqual(writer.render(), ChatJSON(history).render())
        exact = len(writer.render())
        self.assertEqual(ChatJSON(history, limit=exact).render(), writer.render())
        with patch.object(active, "record", side_effect=AssertionError("read past budget")):
            full = ChatJSON(history + [active], limit=exact - 1)
            self.assertIsNone(full.render(active))


class ChatMountTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(controller, "SANDBOX_CHAT_JSON", True))
        self.enterContext(patch.object(controller, "TOOL_HISTORY_MODE", "none"))
        self.files = TemporaryFiles({}, lambda: True)
        self.received = []
        self.requests = []

    async def capture(self, deadline, *, on_admitted, chat_json, files, **kwargs):
        if chat_json is not None:
            self.assertTrue(self.files.lock.locked())
        on_admitted()
        self.received.append((chat_json, files))
        return ProgramResult("ok", output=())

    async def stream_reply(self, messages, *, instructions, tools, **kwargs):
        self.requests.append((instructions, tools, json.dumps(messages)))
        if len(self.requests) == 1:
            yield [PYTHON, BASH]
        else:
            yield "OK"

    async def ask(self, history, *, spoken=False, access=True, text="next", temporary=False, controls=None):
        runner = Mock(available=True, run=self.capture)
        handlers = select_reply_tools(None, owner="guest", runner=runner, files=self.files if access else None,
                                      allow_bash=True)
        chat = Conversation(history, model="local", temporary=temporary)
        async for event in chat.reply(self, text, handlers=handlers, spoken=spoken, controls=controls):
            pass
        self.assertEqual(event["type"], "done")
        return chat.turns[-1]

    async def test_complete_record_across_modes_and_voice_with_one_encoding_per_round(self):
        for mode in ("placeholder", "minimal", "none"):
            for spoken in (False, True):
                self.received.clear()
                self.requests.clear()
                turns = records()
                with (
                    patch.object(controller, "TOOL_HISTORY_MODE", mode),
                    patch.object(ChatJSON, "render", autospec=True, side_effect=ChatJSON.render) as render,
                    patch.object(turns[0], "record", wraps=turns[0].record) as encode,
                ):
                    current = await self.ask(turns.copy(), spoken=spoken)
                    self.assertEqual(render.call_count, 2)
                    encode.assert_called_once_with()
                first, second = self.received
                self.assertIs(first[0], second[0])
                self.assertTrue(current.transcript_access)
                self.assertEqual(current.rounds[0]["transcript"], {"state": "available", "bytes": len(first[0])})
                initial = ChatTurn(current.messages[:1], current.model, created_at=current.created_at,
                                   mode=mode, transcript_access=True)
                self.assertEqual(first[0], ChatJSON(turns).render(initial))
                self.assertTrue(all(prompt.count(prompts.CHAT_JSON_INSTRUCTIONS) == 1
                                    for prompt, _, _ in self.requests))
                self.assertNotIn("hidden", first[0].decode())
                self.assertIn(b'"status": "failed"', first[0])
                self.assertNotIn("model_error", self.requests[0][2])

    @patch.object(controller, "TOOL_HISTORY_MODE", "auto")
    async def test_temporary_auto_uses_the_same_omission_test_without_preferences(self):
        for size in (500, 5000):
            self.requests.clear()
            self.received.clear()
            history = records()
            history[0].messages[3]["content"] = "1" * size
            controls = {"context_limit_tokens": 8192, "max_output_tokens": 8192}
            current = await self.ask(history, temporary=True, controls=controls)
            self.assertEqual(current.full_from, int(size > 500))
            self.assertEqual(self.received[0][0] is not None, size > 500)
            self.assertNotIn("transcript_access", current.record())
            self.assertTrue(all("transcript" not in step for step in current.rounds))

    async def test_no_snapshot_for_full_or_when_nothing_was_omitted(self):
        failed = records()[0]
        failed.status = "failed"
        plain = ChatTurn([{"role": "user", "content": "hello"}], "local")
        for mode in ("none", "minimal", "placeholder", "full", "auto"):
            with patch.object(controller, "TOOL_HISTORY_MODE", mode), patch.object(
                controller, "ChatJSON", side_effect=AssertionError("unexpected snapshot")
            ):
                for history in ([], [failed, plain], records() if mode in ("auto", "full") else [failed]):
                    self.requests.clear()
                    current = await self.ask(history)
                    self.assertEqual([s["transcript"] for s in current.rounds], [{"state": "nothing_omitted"}] * 2)
                    self.assertTrue(all("/chat.json" not in p for p, _, _ in self.requests))
        self.assertTrue(all(data is None for data, _ in self.received))

    @patch.object(controller, "TOOL_HISTORY_MODE", "placeholder")
    async def test_exact_limit_then_round_crosses_it_and_one_byte_over(self):
        history = records()[:1]
        active = ChatTurn([{"role": "user", "content": "next"}], "local", mode="placeholder", transcript_access=True)
        history[0].messages[0]["content"] += "x" * (MAX_CHAT_BYTES - len(ChatJSON(history).render(active)))
        current = await self.ask(history.copy())
        self.assertEqual(current.rounds[0]["transcript"], {"state": "available", "bytes": MAX_CHAT_BYTES})
        self.assertEqual(current.rounds[1]["transcript"], {"state": "too_large"})
        self.assertEqual(len(self.received[0][0]), MAX_CHAT_BYTES)
        self.assertIn(prompts.CHAT_JSON_INSTRUCTIONS, self.requests[0][0])
        self.assertIn("turns[0].messages[2].content", self.requests[0][2])
        self.assertNotIn("/chat.json", self.requests[1][0] + self.requests[1][2])
        self.assertIn("[Tool succeeded. Result omitted.]", self.requests[1][2])
        self.requests.clear()
        self.received.clear()
        current = await self.ask(history.copy(), text="next!")
        self.assertEqual(current.rounds[0]["transcript"], {"state": "too_large"})
        self.assertTrue(all(data is None for data, _ in self.received))
        self.assertTrue(all("/chat.json" not in p for p, _, _ in self.requests))

    async def test_no_serialization_without_permission_or_when_disabled(self):
        for enabled, access in ((False, True), (True, False)):
            self.requests.clear()
            with patch.object(controller, "SANDBOX_CHAT_JSON", enabled), patch.object(
                controller, "ChatJSON", side_effect=AssertionError("unexpected snapshot")
            ):
                current = await self.ask(records(), access=access)
            expected = "no_eligible_tools" if enabled else "server"
            self.assertTrue(all(step["transcript"] == {"state": expected} for step in current.rounds))
            self.assertTrue(all("/chat.json" not in p and len(t) == 2 for p, t, _ in self.requests))
        self.assertTrue(all(data is None for data, _ in self.received))

    async def test_failed_calls_release_chat_and_file_bytes_before_the_next_round(self):
        released = []

        class Payload(bytes):
            def __del__(self):
                released.append(self.decode())

        async def load():
            return (Entry("input/test", Payload(b"files"), 0),)

        async def fail(*args, on_admitted, **kwargs):
            on_admitted()
            if kwargs["profile"] == "python":
                raise SandboxError("Disconnected", reason="disconnect")
            raise TimeoutError

        async def stream(messages, *, round_details, **kwargs):
            number = round_details["number"]
            self.assertCountEqual(released, ["chat", "files"] * (number - 1))
            if number <= 2:
                yield [PYTHON if number == 1 else BASH]
            else:
                yield "OK"

        if gc.isenabled():
            gc.disable()
            self.addCleanup(gc.enable)
        with (
            patch.object(ChatJSON, "render", lambda writer, turn: Payload(b"chat")),
            patch.object(self.files, "load", load),
            patch.object(self, "capture", fail),
            patch.object(self, "stream_reply", stream),
        ):
            turn = await self.ask(records())
        self.assertEqual([tool["outcome"] for tool in turn.tool_outcomes], ["failed", "failed"])
        self.assertCountEqual(released, ["chat", "files"] * 2 + ["chat"])

    async def test_returning_runner_waits_for_a_round_with_a_snapshot(self):
        runner = Mock(available=True, run=self.capture)
        search = WebSearch(None)

        async def offline_search(request):
            runner.available = False
            return []

        async def stream(messages, *, round_details, instructions, **kwargs):
            self.assertIn(prompts.CHAT_JSON_INSTRUCTIONS, instructions)
            match round_details["number"]:
                case 1:
                    yield [SEARCH]
                case 2:
                    self.assertEqual(round_details["transcript"]["state"], "no_eligible_tools")
                    runner.available = True
                    yield [PYTHON]
                case 3:
                    self.assertIn("error", json.loads(messages[-1]["content"]))
                    yield [BASH]
                case _:
                    yield "OK"

        search.search = offline_search
        handlers = select_reply_tools(search, owner="guest", runner=runner, files=self.files, allow_bash=True)
        with patch.object(self, "stream_reply", stream), patch(MODE, "placeholder"):
            async for event in Conversation(records()).reply(self, "test", handlers=handlers):
                pass
        self.assertEqual(event["type"], "done")
        [received] = self.received
        self.assertIsNotNone(received[0])

    async def test_no_snapshot_on_final_round_without_file_tools(self):
        class LastCall:
            available = True

            async def run(inner, *args, **kwargs):
                inner.available = False
                return await self.capture(*args, **kwargs)

        handlers = select_reply_tools(None, owner="guest", runner=LastCall(), files=self.files, allow_bash=True)
        with patch.object(ChatJSON, "render", autospec=True, return_value=b"{}") as render:
            conversation = Conversation(records())
            async for event in conversation.reply(self, "test", handlers=handlers):
                pass
        self.assertEqual(event["type"], "done")
        render.assert_called_once()
        self.assertEqual([s["transcript"] for s in conversation.turns[-1].rounds], [
            {"state": "available", "bytes": 2}, {"state": "no_eligible_tools"},
        ])
        self.assertIn(prompts.CHAT_JSON_INSTRUCTIONS, self.requests[0][0])
        self.assertEqual(self.requests[1][:2], self.requests[0][:2])

    async def test_cancellation_releases_the_lock_and_a_new_session_sees_no_previous_chat(self):
        started = asyncio.Event()
        async def hold(*args, on_admitted, **kwargs):
            on_admitted()
            started.set()
            await asyncio.Event().wait()

        with patch.object(self, "capture", hold):
            pending = asyncio.create_task(self.ask(records()))
            await asyncio.wait_for(started.wait(), 2)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertFalse(self.files.lock.locked())
        self.requests.clear()
        await self.ask([])
        self.assertIsNone(self.received[0][0])


class ChatJSONTrialTests(unittest.IsolatedAsyncioTestCase):
    def test_draws_are_absent_from_none_and_present_in_full(self):
        for i in range(len(CASES)):
            history, question, codes = fixture(i, "local")
            chat = Conversation(history)
            for value in codes:
                self.assertNotIn(value, question + json.dumps(chat._model_history("none")))
                self.assertIn(value, json.dumps(chat._model_history("full")))
        self.assertEqual(len(history), 50)

    async def test_control_changes_only_the_visible_answer_and_hint_only_the_instructions(self):
        requests = []

        class Pool:
            model = "local"

            async def stream_reply(self, messages, *, instructions, **kwargs):
                requests.append((messages, instructions))
                yield "OK"

        for visible in (False, True):
            for hint in (False, True):
                await trial(Pool(), Mock(available=True), {}, 0, "visible" if visible else "file", hint=hint)
        for pair in (requests[:2], requests[2:]):
            self.assertEqual(pair[0][0], pair[1][0])
            self.assertEqual(pair[0][1] + HINT, pair[1][1])
        self.assertEqual(requests[0][0][-1], requests[2][0][-1])
        self.assertEqual(requests[0][1], requests[2][1])
        self.assertNotIn(CASES[0][3], str(requests[0][0]))
        self.assertIn(CASES[0][3], str(requests[2][0]))

    async def test_batch_uses_one_snapshot_and_next_round_includes_only_completed_work(self):
        snapshots = []

        class Runner:
            available = True

            async def run(self, deadline, *, on_admitted, files, chat_json, **kwargs):
                on_admitted()
                snapshots.append((files, chat_json))
                return ProgramResult("Result", output=())

        class Pool:
            model = "local"

            async def stream_reply(self, messages, *, instructions, round_details, **kwargs):
                if NOTICE not in instructions:
                    raise AssertionError("Missing trial instructions")
                if round_details["number"] == 1:
                    yield {"type": "reasoning_delta", "text": "Step one"}
                    yield [PYTHON, BASH]
                elif round_details["number"] == 2:
                    yield [{**PYTHON, "id": "next"}]
                else:
                    yield "Done."

        result = await trial(Pool(), Runner(), {}, 0, "file")
        self.assertEqual(result["status"], "completed")
        first, parallel, second = snapshots
        self.assertEqual(first[0], ())
        self.assertIs(first[1], parallel[1])
        self.assertEqual(PATH, "chat.json")
        self.assertIn(CASES[0][3], first[1].decode())
        before, after = (json.loads(entries[1])["turns"][-1] for entries in (first, second))
        self.assertEqual(before["status"], "in_progress")
        self.assertTrue(before["transcript_access"])
        self.assertEqual(before["rounds"], [])
        self.assertEqual(after["rounds"][0]["transcript"], {"state": "available", "bytes": len(first[1])})
        self.assertEqual([m["role"] for m in before["messages"]], ["user"])
        self.assertEqual([m["role"] for m in after["messages"]], ["user", "assistant", "tool", "tool"])
        self.assertEqual(len(after["rounds"]), 1)
        self.assertEqual(after["rounds"][0]["reasoning"]["head"], "Step one")
