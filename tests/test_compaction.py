"""Automatic history projection, conditional snapshots and context rejections."""

import json
import re
import unittest
from unittest.mock import patch

import httpx

from app.config import LIMITS, Limits
from app.conversation.compaction import HistoryIndex, compact, message_tokens, tokens, _previous_size, _saving
from app.conversation.controller import Conversation
from app.conversation.model import ChatJSON, ChatTurn
from app.main import app
from app.upstreams.sandbox.client import ProgramResult
from app.upstreams.sandbox.files import Entry
from test_chat_json import records
from test_chat_tools import ChatFixture
from test_round_records import event
from test_tool_history import PYTHON, response


def question(window=10000, model="first"):
    return ChatTurn([{"role": "user", "content": "next"}], model, context_window=window, mode="auto")


def batch(size):
    turn = records()[0]
    turn.messages[3]["content"] = "é" * (size // 2) + "1" * (size % 2)
    return turn


def exchange(i, size=1200):
    return ChatTurn([{"role": "user", "content": f"Question {i}"},
                     {"role": "assistant", "content": str(i % 10) * size}], "first")


class HistoryIndexTests(unittest.TestCase):
    def test_one_line_per_question_and_original_positions_even_after_failures(self):
        old, failed, incomplete = records()
        failed.messages[0] = {"role": "user", "content": "never quote this"}
        old.messages[0] = {"role": "user", "content": 'Do this\n"now"\u0085\u2028\u2029' + "🐈" * 250}
        old.uploads = ['bad"\nname.csv', 'é.txt']
        turns = [failed, failed, old, incomplete]
        before = ChatJSON(turns).render()
        for linked in (False, True):
            index = HistoryIndex(turns, len(turns), linked).text()
            rows = [s for s in index.splitlines() if not s.startswith("[") and s]
            self.assertEqual(len(rows), 2)
            self.assertNotIn("never quote", index)
            self.assertEqual("unavailable" in index, not linked)
            self.assertEqual("turns[" in index, linked)
            line = rows[0].removeprefix("turns[2] " if linked else "Turn 3 ")
            self.assertEqual([json.loads(s) for s in line.split(" · ")],
                             [old.user[:199] + "…", "web_search", "run_python", *old.uploads])
            self.assertNotIn("run_python", rows[-1])
            self.assertNotIn("private", index)
        self.assertEqual(ChatJSON(turns).render(), before)
        self.assertFalse(HistoryIndex(turns, 2, True).text())

    def test_cap_includes_framing_keeps_whole_lines_and_skips_an_oversized_entry(self):
        turns = [exchange(i) for i in range(40)]
        for t in turns:
            t.messages[0]["content"] += "🐈" * 150
        for linked in (True, False):
            index = HistoryIndex(turns, 40, linked).text()
            self.assertLessEqual(len(index.encode()), 6144)
            self.assertEqual(index.count("Older history omitted"), 1)
            ids = [int(i) for i in re.findall(r"Question (\d+)", index)]
            self.assertEqual(ids, list(range(40 - len(ids), 40)))
            self.assertEqual(len(ids), 9)
        turns[-2].uploads = [f"{i}" + "é" * 110 for i in range(30)]
        self.assertEqual(HistoryIndex(turns, 39, True).text().count("Question"), 0)
        self.assertIn("Older history omitted", HistoryIndex(turns, 39, True).text())
        self.assertEqual(HistoryIndex(turns, 40, True).text().count("Question"), 1)

    def test_notice_fits_even_when_newer_lines_alone_fill_the_budget(self):
        turns = [exchange(0), exchange(1)]
        turns[1].uploads = ["x"]
        padding = 6144 - len(HistoryIndex(turns, 2, True).text().encode())
        turns[1].uploads[0] += "x" * padding
        self.assertEqual(len(HistoryIndex(turns, 2, True).text().encode()), 6144)
        turns[0].messages[0]["content"] += "x"
        index = HistoryIndex(turns, 2, True).text()
        self.assertLessEqual(len(index.encode()), 6144)
        self.assertEqual(index.count("Older history omitted"), 1)
        self.assertNotIn("Question", index)

    def test_forty_turns_protect_recent_pair_and_resume_both_boundaries(self):
        for tools in (False, True):
            turns = [exchange(i) for i in range(40)]
            if tools:
                turns[36] = batch(3500)
            original = ChatJSON(turns).render()
            current = question(20000)
            a, b = compact(turns, current, current.messages, 50, 4000, True)
            self.assertTrue(0 < a <= b <= 38)
            self.assertEqual(a < b, tools)
            projected = Conversation(turns)._model_history("auto", b, True, a)
            self.assertEqual(projected[-4:], turns[38].messages + turns[39].messages)
            self.assertEqual("turns[36].messages[3]" in str(projected), tools)
            current.placeholder_from, current.full_from = a, b
            saved = ChatTurn(**json.loads(current.to_json()))
            next_turn = question(20000)
            self.assertEqual(compact(turns + [saved], next_turn, next_turn.messages, 50, 4000, True), (a, b))
            tighter = compact(turns, saved, saved.messages, 50, 4000, True, retry=True)
            self.assertGreater(tighter[0], a)
            self.assertGreaterEqual(tighter[1], b)
            self.assertEqual(compact(turns, saved, saved.messages, 50, 4000, True, retry=True), tighter)
            self.assertEqual(ChatJSON(turns).render(), original)
            larger = question(200000)
            self.assertEqual(compact(turns + [saved], larger, larger.messages, 50, 4000, True), (0, 0))

    def test_reopened_interrupted_turn_counts_existing_index_toward_trigger(self):
        turns = [exchange(i, 2000) for i in range(43)]
        for old in turns[:40]:
            old.messages[0]["content"] += "é" * 140
        last = turns[-1]
        last.status, last.mode, last.context_window = "interrupted", "auto", 10000
        last.placeholder_from = last.full_from = 40
        turns[-1] = ChatTurn(**json.loads(last.to_json()))
        current = question()
        plain = message_tokens(Conversation(turns[40:])._model_history("full") + current.messages)
        self.assertLess(plain, 7000)
        self.assertGreater(plain + HistoryIndex(turns, 40, False).cost, 7000)
        self.assertEqual(compact(turns, current, current.messages, 0, 1024, False), (41, 41))

    def test_advancing_index_and_reopen_keep_identical_lines_and_cost(self):
        turns = [exchange(i) for i in range(90)]
        for i, t in enumerate(turns):
            if i % 11 in (2, 3):
                t.status = "failed"
            t.uploads = [f"file-{j}.txt" for j in range(i % 12)]
            t.messages[0]["content"] += "🌙" * (i % 201)
        turns[40].uploads = ["z" * 220] * 32
        for linked in (False, True):
            running = HistoryIndex(turns, 0, linked)
            for i, t in enumerate(turns):
                if t.status != "failed":
                    running.add(i, t)
                restored = HistoryIndex(turns, i + 1, linked)
                self.assertEqual(running.text(), restored.text())
                self.assertEqual(running.cost, restored.cost)
                self.assertLessEqual(len(restored.text().encode()), 6144)

    def test_expensive_upload_names_do_not_force_a_recent_turn_into_the_index(self):
        turns = [exchange(0, 800), exchange(1, 1), exchange(2, 3400), exchange(3, 3400)]
        turns[1].uploads = [str(i) + "y" * 180 + ".csv" for i in range(24)]
        current = question()
        # Indexing just the first turn fits the ceiling. Adding the uploads costs more than it saves.
        self.assertEqual(compact(turns, current, current.messages, 0, 2700, False), (1, 1))

    def test_only_touch_recent_pair_above_ceiling_and_only_retry_if_smaller(self):
        turns = [exchange(i, 3700) for i in range(2)]
        current = question()
        for linked in (True, False):
            self.assertEqual(compact(turns, current, current.messages, 0, 2400, linked), (0, 0))
            self.assertEqual(compact(turns, current, current.messages, 0, 3000, linked), (1, 1))
            self.assertEqual(compact(turns, current, current.messages, 0, 8500, linked), (2, 2))
            current.full_from = 0
            self.assertEqual(compact([exchange(0, 1)], current, current.messages, 0, 1000, linked, retry=True), (0, 0))


class AutoHistoryTests(unittest.TestCase):
    def test_selective_projection_and_every_address_use_the_original_bytes(self):
        _, failed, incomplete = records()
        turns = [failed, incomplete, *(batch(n) for n in (499, 500, 501, 600, 501))]
        turns[-1].status = "interrupted"
        turns[-1].messages[2:4] = reversed(turns[-1].messages[2:4])
        original = ChatJSON(turns).render()
        saved = json.loads(original)["turns"]
        chat = Conversation(turns)
        for mode, count in (("auto", 3), ("placeholder", 10)):
            projected = chat._model_history(mode, len(turns), True)
            results = [m for m in projected if m["role"] == "tool"]
            self.assertEqual(len(results), 10)
            references = 0
            for index, message in enumerate(results):
                old = turns[2 + index // 2]
                key, body = message["tool_call_id"], message["content"]
                source = next(m for m in old.messages if m.get("tool_call_id") == key)
                if mode == "auto" and len(source["content"].encode()) <= 500:
                    self.assertEqual(body, source["content"])
                    continue
                i, j = map(int, re.search(r"turns\[(\d+)\]\.messages\[(\d+)\]\.content", body).groups())
                self.assertEqual(i, 2 + index // 2)
                self.assertEqual(saved[i]["messages"][j], source)
                references += 1
            self.assertEqual(references, count)
            self.assertNotIn("/chat.json", str(chat._model_history(mode, len(turns))))
            self.assertEqual(ChatJSON(turns).render(), original)

    def test_thresholds_protection_output_reservation_and_unknown_window(self):
        for target, trigger in [(0, 70), (40, 40), (60, 50), (30, 100)]:
            with self.assertRaises(ValueError):
                Limits.model_validate({**LIMITS.model_dump(), "compaction_trigger_pct": trigger,
                                       "compaction_target_pct": target})
        old = batch(3000)
        plain = question()
        for history, window, size, reserve, expected in [
            ([old, plain, plain], 10000, 7000, 0, 0),
            ([old, plain, plain], 10000, 7001, 0, 1),
            ([old, plain], 10000, 7500, 2500, 0),
            ([old, plain], 10000, 6500, 3501, 1),
            ([old, plain], None, 100000, 0, 0),
            ([plain, old, old, plain], 10000, 9000, 0, 2),
        ]:
            current = question(window)
            active = current.messages
            header = size - message_tokens(Conversation(history)._model_history("full") + active)
            self.assertGreaterEqual(header, 0)
            self.assertEqual(compact(history, current, active, header, reserve, False)[1], expected)

    def test_reasoning_header_and_cached_usage_then_one_delta_for_the_whole_batch(self):
        old = batch(2500)
        old.context_window = 10000
        a, b = old.rounds
        a.update(header_tokens=100, metrics={"engine_prompt_tokens": 4000, "engine_output_tokens": 250,
                                            "engine_reasoning_tokens": 0})
        b.update(header_tokens=100, metrics={"engine_prompt_tokens": 5250, "engine_cached_prompt_tokens": 4200,
                                            "engine_output_tokens": 400, "engine_reasoning_tokens": 10})
        self.assertEqual(_previous_size(old, 115), 5250 + 400 - 250 - 10 + 15)
        a["reasoning"]["original_bytes"] = 17
        self.assertEqual(_previous_size(old, 100), 5250 + 400 - 5 - 10)
        retained = sum(tokens(m["content"]) for m in old.history("auto", 0) if m["role"] == "tool")
        self.assertEqual(_saving(old, question(), 0), 1000 - retained)
        fallback = sum(tokens(m["content"]) for m in old.messages if m["role"] == "tool") - retained
        self.assertEqual(_saving(old, question(model="other"), 0), fallback)
        b["prior_reasoning_omitted"] = True
        self.assertEqual(_previous_size(old, 100), 5250 + 400 - 10)
        self.assertEqual(_saving(old, question(), 0), fallback)
        del b["prior_reasoning_omitted"]
        b["header_tokens"] += 1
        self.assertEqual(_saving(old, question(), 0), fallback)

    def test_temporary_chat_reuses_measured_prompt_after_compaction(self):
        previous = batch(1500)
        previous.mode, previous.context_window, previous.full_from = "auto", 10000, 1
        previous.rounds[0].pop("reasoning")
        previous.rounds[1]["metrics"] = {"engine_prompt_tokens": 9300, "engine_output_tokens": 80}
        current = question()
        turns = [batch(2000), previous]
        self.assertEqual(compact(turns, current, current.messages, 0, 1024, True)[1], 2)
        previous.rounds[1]["transcript"] = {"state": "off"}
        self.assertEqual(compact(turns, current, current.messages, 0, 1024, True), (0, 1))

    def test_resume_only_for_matching_mode_model_and_window_and_skip_failures(self):
        old, failed, _ = records()
        previous = question()
        previous.full_from = 1
        for model, window, mode, start in [("first", 10000, "auto", 1), ("other", 10000, "auto", 0),
                                           ("first", 20000, "auto", 0), ("first", 10000, "full", 0)]:
            current = question(window, model)
            previous.mode = mode
            self.assertEqual(compact([old, previous, failed], current, current.messages, 0, 1024, False), (0, start))


REFUSED = event("failed", error={"code": "context_limit_exceeded"})


class AutoRetryTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("app.conversation.controller.SANDBOX_CHAT_JSON", True))
        self.path = self.chat()
        self.set_settings(self.path, "auto")

    window = 32768

    def pool(self, request):
        result = super().pool(request)
        if request.url.path == "/v1/admin/models":
            data = result.json()
            data["models"][0]["context_limit_tokens"] = self.window
            return httpx.Response(200, json=data)
        return result

    def send(self, *answers):
        self.replies.extend(answers)
        result = self.client.post(self.path + "/messages?dev", json={"text": "Question"})
        events = [json.loads(line) for line in result.text.splitlines()]
        return [e for e in events if e["type"] == "pool_trace"], events[-1]

    def seed(self, repeats=800):
        self.runner.run.return_value = ProgramResult("12345" * repeats)
        _, final = self.send(response(tool_calls=[PYTHON]), response("Done"))
        self.assertEqual(final["type"], "done")
        self.runner.run.reset_mock()

    def test_window_from_pool_and_reserved_tokens_drive_the_actual_request(self):
        self.seed()
        self.window = 8192
        traces, final = self.send(response("Compacted"))
        self.assertEqual(len(traces), 1)
        self.assertIn("turns[0].messages[2].content", self.requests[-1]["messages"][2]["content"])
        self.assertNotIn("context_limit_tokens", self.requests[-1])
        self.assertEqual(self.requests[-1]["decoding"]["max_tokens"], 4096)
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        self.assertEqual((saved["full_from"], saved["context_window"]), (1, 8192))
        self.window = 32768
        self.send(response("Restored"))
        self.assertIn("12345", self.requests[-1]["messages"][2]["content"])
        self.assertNotIn("/chat.json", self.requests[-1]["instructions"])

    def test_first_request_and_reopen_delete_and_restore_boundary(self):
        self.window = None
        self.seed()
        traces, final = self.send(REFUSED, response("Recovered"))
        self.assertEqual(final["type"], "done")
        self.assertEqual([t["round"] for t in traces], [1, 2])
        first, retry = [t["exchange"] for t in traces]
        self.assertEqual(first["metadata"]["error_code"], "context_limit_exceeded")
        self.assertEqual(first["metadata"]["transcript"]["state"], "nothing_omitted")
        self.assertEqual(retry["metadata"]["transcript"]["state"], "available")
        self.assertNotIn("reuse", traces[1])
        self.assertIn("turns[0].messages[2].content", retry["request"]["messages"][2]["content"])
        self.assertNotIn("context_limit_tokens", self.requests[-1])
        url = f"{self.path}/turns/{final['turn_id']}"
        app.state.conversations.clear()
        saved = self.client.get(url).json()
        self.assertEqual(saved["full_from"], 1)
        self.assertEqual([r["status"] for r in saved["rounds"]], ["context_limit_exceeded", "completed"])
        _, next_turn = self.send(response("More"))
        self.assertEqual(self.requests[-1]["messages"][2], retry["request"]["messages"][2])
        self.assertEqual(self.client.delete(f"{self.path}/turns/{next_turn['turn_id']}").status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.send(response("Again"))
        self.assertEqual(self.requests[-1]["messages"][2], first["request"]["messages"][2])

    def test_index_only_retry_prefixes_the_current_question_and_keeps_stored_text(self):
        for access in (True, False):
            with self.subTest(access=access):
                self.path = self.chat()
                self.set_settings(self.path, "auto", access)
                _, original = self.send(response("7" * 2200))
                traces, final = self.send(REFUSED, response("Recovered"))
                self.assertEqual(final["type"], "done")
                retry = traces[-1]["exchange"]
                self.assertEqual(retry["metadata"]["history_messages"], 0)
                self.assertEqual(retry["metadata"]["transcript"]["state"], "available" if access else "off")
                system, user = retry["request"]["messages"]
                self.assertEqual(system["role"], "system")
                self.assertNotIn("Earlier conversation", system["content"])
                self.assertEqual(user["role"], "user")
                self.assertTrue(user["content"].endswith("]\n\nQuestion"))
                self.assertIn('turns[0] "Question"' if access else 'Turn 1 "Question"', user["content"])
                self.assertNotIn("777", user["content"])
                self.assertEqual("turns[" in user["content"], access)
                self.assertEqual("/chat.json" in retry["request"]["instructions"], access)
                app.state.conversations.clear()
                saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
                self.assertEqual((saved["placeholder_from"], saved["full_from"]), (1, 1))
                self.assertEqual(saved["messages"][0]["content"], "Question")
                old = self.client.get(f"{self.path}/turns/{original['turn_id']}").json()
                self.assertEqual(old["messages"][1]["content"], "7" * 2200)
                self.send(response("Next"))
                self.assertEqual(self.requests[-1]["messages"][0], user)
                self.assertEqual(self.requests[-1]["messages"][-1]["content"], "Question")

    def test_retry_can_move_only_the_index_boundary(self):
        self.seed(1800)
        self.window = 8192
        traces, final = self.send(REFUSED, response("Recovered"))
        first, retry = [trace["exchange"] for trace in traces]
        self.assertIn("turns[0].messages[2]", first["request"]["messages"][2]["content"])
        self.assertEqual(retry["metadata"]["history_messages"], 0)
        self.assertIn('turns[0] "Question"', retry["request"]["messages"][1]["content"])
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        self.assertEqual((saved["placeholder_from"], saved["full_from"]), (1, 1))

    def test_index_keeps_addresses_when_file_tools_close(self):
        self.send(response("7" * 5500))
        self.window = 8192

        def finish(*args, **kwargs):
            self.runner.available = False
            return self.runner.run.return_value

        self.runner.run.side_effect = finish
        traces, final = self.send(response(tool_calls=[PYTHON]), response("Done"))
        self.assertEqual(final["type"], "done")
        first, last = [trace["exchange"] for trace in traces]
        self.assertEqual(traces[1]["reuse"], len(first["request"]["messages"]))
        self.assertIn('turns[0] "Question"', first["request"]["messages"][1]["content"])
        self.assertEqual(last["metadata"]["transcript"]["state"], "no_eligible_tools")
        self.assertEqual(last["request"]["instructions"], first["request"]["instructions"])
        self.assertIn("/chat.json", last["request"]["instructions"])
        self.assertEqual(last["request"]["messages"][-1]["role"], "tool")
        snapshot = json.loads(self.runner.run.await_args.kwargs["chat_json"])
        self.assertEqual(snapshot["turns"][0]["messages"][1]["content"], "7" * 5500)
        self.assertEqual(snapshot["turns"][1]["messages"][0]["content"], "Question")

    def test_each_call_can_retry_once_in_the_same_turn(self):
        self.seed(1800)
        self.seed()
        _, final = self.send(REFUSED, response(tool_calls=[PYTHON]), REFUSED, response("Recovered"))
        self.assertEqual(final["type"], "done")
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        self.assertEqual([r["status"] for r in saved["rounds"]], ["context_limit_exceeded", "completed"] * 2)
        self.assertEqual(saved["full_from"], 2)
        self.runner.run.assert_awaited_once()

    def test_later_rejection_preserves_live_reasoning_and_published_output(self):
        self.seed()
        self.runner.run.return_value = ProgramResult("new", output=(Entry("output/one", b"saved", 1),))
        reason = "note " * 15000
        traces, final = self.send(response(tool_calls=[PYTHON], reasoning_text=reason), REFUSED, response("Yes"))
        self.assertEqual(final["type"], "done")
        self.assertEqual([t["round"] for t in traces], [1, 2, 3])
        self.assertEqual(self.requests[-2]["messages"][-2:], self.requests[-1]["messages"][-2:])
        self.assertEqual(self.requests[-1]["messages"][-2]["reasoning_content"], reason)
        self.runner.run.assert_awaited_once()
        self.assertEqual(self.client.get(self.path + "/output/one").content, b"saved")
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        self.assertTrue(saved["reasoning_truncated"])
        self.assertEqual([m["role"] for m in saved["messages"]], ["user", "assistant", "tool", "assistant"])

    def test_no_retry_after_output_or_without_savings_or_on_second_rejection(self):
        for prefix in ("", event("reasoning_text.delta", delta="note"), event("output_text.delta", delta="text"),
                       event("function_call_arguments.delta", delta="{")):
            if prefix:
                self.seed()
            traces, final = self.send(prefix + REFUSED)
            self.assertEqual(final["code"], "context_limit_exceeded")
            self.assertEqual(len(traces), 1)
        traces, final = self.send(REFUSED, REFUSED)
        self.assertEqual(len(traces), 2)
        self.assertEqual(final["code"], "context_limit_exceeded")
        self.set_settings(self.path, "full")
        traces, final = self.send(REFUSED)
        self.assertEqual(len(traces), 1)
        self.assertEqual(final["code"], "context_limit_exceeded")
