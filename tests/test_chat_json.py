import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from app.conversation.controller import Conversation
from app.conversation.model import ChatJSON, ChatTurn, TurnReasoning
from app.conversation.store import ChatStore
from app.conversation.temporary import Session
from app.upstreams.sandbox.client import ProgramResult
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
            for mode in ("none", "minimal", "placeholder", "full"):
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

            async def run(self, deadline, *, on_admitted, files, **kwargs):
                on_admitted()
                snapshots.append(files)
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
        self.assertEqual([entry.path for entry in first], ["input/.chat", PATH])
        self.assertIs(first[1].data, parallel[1].data)
        before, after = (json.loads(entries[1].data)["turns"][-1] for entries in (first, second))
        self.assertEqual(before["status"], "in_progress")
        self.assertEqual(before["rounds"], [])
        self.assertEqual([m["role"] for m in before["messages"]], ["user"])
        self.assertEqual([m["role"] for m in after["messages"]], ["user", "assistant", "tool", "tool"])
        self.assertEqual(len(after["rounds"]), 1)
        self.assertEqual(after["rounds"][0]["reasoning"]["head"], "Step one")
