"""Offline checks for the summary writer trial."""

import json
import unittest

from app.conversation.model import ChatTurn
from tests.evals import eval_history_summary as writer


def response(turns, text="A historical statement."):
    return {"output_text": json.dumps({"paragraphs": [{"turns": turns, "text": text}]}),
            "metrics": {"engine_finish_reason": "stop"}}


class SummaryTrial(unittest.TestCase):
    def test_frozen_sources_and_cut_boundaries(self):
        for name, case in json.loads((writer.ROOT / "cases.json").read_text()).items():
            history = [ChatTurn(**json.loads(line)) for line in (writer.ROOT / f"{name}.jsonl").read_text().splitlines()]
            self.assertEqual(writer.digest([t.record() for t in history]), case["hash"])
            self.assertEqual(writer.digest(writer.REQUEST), case["request_hash"])
            self.assertEqual(len(history), case["cuts"][-1] + 2)
            stop = case["cuts"][-1]
            data = writer.writer_input(history, stop)
            rows = {r["position"]: r for r in data["exchanges"]}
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

    def test_recovery_keeps_sources_but_drops_invalid_labels(self):
        data = {"exchanges": [{"position": 4}], "previous": {"paragraphs": [{"turns": [1]}]}}
        self.assertTrue(writer.validate(response([1, 4]), data)[1])
        value, valid = writer.validate(response([1, 2, 4, 4, True]), data)
        self.assertFalse(valid)
        self.assertEqual(value["paragraphs"], [{"turns": [1, 4], "text": "A historical statement."}])

    def test_unusable_output(self):
        data = {"exchanges": [{"position": 4}], "previous": None}
        for change in ({"reasoning_text": "unexpected"}, {"metrics": {"engine_finish_reason": "length"}},
                       {"output_text": "{"}, response([4], ""), response([4], "old [T4]"),
                       response([4], "The tests passed (28)."), response([4], "old (1, 4)"),
                       response([4], "é" * 3100)):
            with self.assertRaises(ValueError):
                writer.validate({**response([4]), **change}, data)
