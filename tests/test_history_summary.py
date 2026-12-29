"""Offline checks for the history writer and reader trials."""

import io
import json
import unittest
from contextlib import redirect_stdout
from hashlib import sha256

import httpx

from app.conversation.model import ChatTurn
from tests.evals import eval_history_reader as reader, eval_history_summary as writer


def response(turns, text="A historical statement."):
    return {"output_text": json.dumps({"paragraphs": [{"turns": turns, "text": text}]}),
            "metrics": {"engine_finish_reason": "stop"}}


class SummaryTrial(unittest.TestCase):
    def test_reader_keeps_whole_pairs_and_omits_early_walk_decision(self):
        cases = json.loads((writer.ROOT / "reader.json").read_text())
        chats = dict(reader.fixtures())
        self.assertEqual(cases.keys(), chats.keys())
        for name, turns in chats.items():
            case = cases[name]
            self.assertEqual(writer.digest([t.record() for t in turns]), case["hash"])
            kept = case["kept"]
            self.assertEqual(kept, case["selected"][5 if name == "walk" else 0:])
            self.assertLess(max(kept), len(turns) - 2)
            for access in (False, True):
                notice, = reader.prefix(turns, [], access)
                self.assertEqual(writer.prompts.INDEX_UNAVAILABLE in notice["content"], not access)
                messages = reader.prefix(turns, kept, access)
                self.assertTrue(messages[0]["content"].startswith(notice["content"]))
                self.assertEqual([m["role"] for m in messages[1:-1]], ["user", "assistant"] * len(kept))
                if name == "walk":
                    self.assertNotIn("kluis 73", writer.compact(messages))
                    self.assertIn("Oranjerie", writer.compact(messages))
                if name == "import-long":
                    self.assertIn("bash (exit 2)", writer.compact(messages))
                    self.assertNotIn("tool_calls", writer.compact(messages))

    def test_selection_only_keeps_the_same_question_and_shares_the_first_batch(self):
        fixture = writer.ROOT / "selection.json"
        self.assertEqual(sha256(fixture.read_bytes()).hexdigest(),
                         "cd8b03eac446ad491851fb12a4e15c97953915403c634d423af392257de080b3")
        cases = {name: (cuts, rows) for name, cuts, rows in writer.histories(True)}
        cuts, short = cases["choir-short"]
        _, long = cases["choir-long"]
        for a, b in zip(short, long, strict=True):
            self.assertTrue(b["answer"].endswith(a["answer"]))
            self.assertEqual({**a, "answer": b["answer"]}, b)
            self.assertNotIn("detail", b)

        calls = []

        def respond(request):
            payload = json.loads(request.content)
            rows, _ = json.JSONDecoder().raw_decode(payload["input"])
            self.assertEqual(payload, writer.request("select", rows))
            calls.append([row["position"] for row in rows])
            return httpx.Response(200, json=dict(model=writer.MODEL, metrics={"engine_finish_reason": "stop"},
                                                 output_text='{"positions":[]}'))

        with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as client:
            with redirect_stdout(io.StringIO()):
                writer.run(client, io.StringIO(), "choir-short", cuts, short, 1, True)
        expected = [(0, 6), (6, 12), (5, 12), (12, 18), (11, 18)]
        self.assertEqual(calls, [list(range(a, b)) for a, b in expected])

    def test_frozen_sources_and_cut_boundaries(self):
        for name, case in json.loads((writer.ROOT / "cases.json").read_text()).items():
            history = [ChatTurn(**json.loads(line)) for line in (writer.ROOT / f"{name}.jsonl").read_text().splitlines()]
            self.assertEqual(writer.digest([t.record() for t in history]), case["hash"])
            self.assertEqual(writer.REQUEST_HASH, case["request_hash"])
            self.assertEqual(len(history), case["cuts"][-1] + 2)
            stop = case["cuts"][-1]
            data = writer.exchanges(history, 0, stop)
            rows = {r["position"]: r for r in data}
            self.assertEqual(list(rows), [i for i in range(stop) if history[i].status != "failed"])
            self.assertEqual(rows[0]["uploads"], history[0].uploads)
            for record in history:
                for m in record.messages:
                    if m["role"] == "tool":
                        body = json.loads(m["content"])
                        if "token_hex" in record.messages[1]["tool_calls"][0]["function"]["arguments"]:
                            for code in body["stdout"].split():
                                self.assertNotIn(code, str(data))
                                self.assertEqual(str(history).count(code), 1)
            if name == "en":
                self.assertEqual(rows[case["scripted"]["tests"]]["tools"], ["bash (exit 1)"])
                self.assertTrue(rows[case["scripted"]["short"]]["truncated"])
            else:
                self.assertTrue(rows[case["scripted"]["speech"]]["interrupted"])

    def test_selection_preserves_the_original_records_in_order(self):
        rows = [{"position": 2, "user": "Agreed."}, {"position": 4, "answer": "It worked."}]
        self.assertEqual(writer.selected(rows, {"positions": [4, 2]}), rows)
        self.assertEqual(writer.selected(rows, {"positions": []}), [])
        for ids in ([1], [True], [4, 4], ["2"], 2):
            with self.assertRaises(ValueError):
                writer.selected(rows, {"positions": ids})
        for phase in ("select", "write"):
            request = writer.request(phase, rows)
            self.assertFalse(request["allow_remote"])
            self.assertEqual(request["thinking"], "disabled")
            self.assertIn("Agreed.", request["input"])

    def test_only_selected_positions_can_be_cited(self):
        data = [{"position": 1}, {"position": 4}]
        self.assertTrue(writer.validate("write", response([1, 4]), data)[1])
        value, valid = writer.validate("write", response([1, 2, 4, 4, True]), data)
        self.assertFalse(valid)
        self.assertEqual(value["paragraphs"], [{"turns": [1, 4], "text": "A historical statement."}])

    def test_unusable_output(self):
        data = [{"position": 4}]
        for change in ({"reasoning_text": "unexpected"}, {"metrics": {"engine_finish_reason": "length"}},
                       {"output_text": "{"}, response([4], ""), response([4], "old [T4]"),
                       response([4], "The tests passed (28)."), response([4], "old (1, 4)"),
                       response([4], "é" * 3100)):
            with self.assertRaises(ValueError):
                writer.validate("write", {**response([4]), **change}, data)
