"""Automatic history projection, conditional history tools and context rejections."""

import json
import unittest
from unittest.mock import patch

import httpx

from app.agent.history.compaction import compact as plan_history, _previous_size, _saving
from app.agent.history.render import history_notice, model_history, turn_history
from app.agent.history.tokens import message_tokens, tokens
from app.agent.prompts import history as history_prompts
from app.agent.prompts import reply as reply_prompts
from app.chats.turns import ChatTurn
from app.config import LIMITS, Limits
from app.main import app
from app.upstreams.sandbox.client import ProgramResult
from app.upstreams.sandbox.files import Entry
from test_chat_json import records
from test_chat_tools import ChatFixture
from test_round_records import event
from test_tool_history import PYTHON, budget, call, response


def compact(*args, **kwargs):
    return plan_history(*args, **kwargs).bounds


def question(window=10000, model="first"):
    return ChatTurn([{"role": "user", "content": "next"}], model, context_window=window, mode="auto")


def batch(size):
    turn = records()[0]
    turn.messages[3]["content"] = "é" * (size // 2) + "1" * (size % 2)
    return turn


def exchange(i, size=1200):
    return ChatTurn([{"role": "user", "content": f"Question {i}"},
                     {"role": "assistant", "content": str(i % 10) * size}], "first")


class HistoryBoundaryTests(unittest.TestCase):
    def test_forty_turns_protect_recent_pair_and_resume_both_boundaries(self):
        for tools in (False, True):
            turns = [exchange(i) for i in range(40)]
            if tools:
                turns[36] = batch(3500)
            original = [t.to_json() for t in turns]
            current = question(20000)
            a, b = compact(turns, current, current.messages, 50, 4000, True)
            self.assertTrue(0 < a <= b <= 38)
            self.assertEqual(a < b, tools)
            projected = model_history(turns, "auto", b, True, a)
            self.assertEqual(projected[-4:], turns[38].messages + turns[39].messages)
            self.assertEqual("turn 36 with read_history, scope tools" in str(projected), tools)
            current.placeholder_from, current.full_from = a, b
            saved = ChatTurn(**json.loads(current.to_json()))
            next_turn = question(20000)
            self.assertEqual(compact(turns + [saved], next_turn, next_turn.messages, 50, 4000, True), (a, b))
            tighter = compact(turns, saved, saved.messages, 50, 4000, True, retry=True)
            self.assertGreater(tighter[0], a)
            self.assertGreaterEqual(tighter[1], b)
            self.assertEqual(compact(turns, saved, saved.messages, 50, 4000, True, retry=True), tighter)
            self.assertEqual([t.to_json() for t in turns], original)
            larger = question(200000)
            self.assertEqual(compact(turns + [saved], larger, larger.messages, 50, 4000, True), (0, 0))

    def test_reopen_counts_the_notice_once_regardless_of_removed_content(self):
        turns = [exchange(i, 2000) for i in range(43)]
        turns[0].uploads = ["x" * 190] * 40
        last = turns[-1]
        last.status, last.mode, last.context_window = "interrupted", "auto", 10000
        last.placeholder_from = last.full_from = 40
        turns[-1] = ChatTurn(**json.loads(last.to_json()))
        current = question()
        plain = message_tokens(model_history(turns[40:], "full") + current.messages)
        header = 7000 - plain - tokens(history_notice(False))
        self.assertEqual(compact(turns, current, current.messages, header, 1024, False), (40, 40))
        self.assertEqual(compact(turns, current, current.messages, header + 1, 1024, False), (41, 41))

    def test_first_omission_includes_notice_when_choosing_where_to_stop(self):
        turns = [exchange(0, 4000), exchange(1, 800), exchange(2), exchange(3)]
        current = question()
        kept = message_tokens(model_history(turns[1:], "full") + current.messages)
        header = 4000 - kept - tokens(history_notice(False))
        self.assertEqual(compact(turns, current, current.messages, header, 1024, False), (1, 1))
        self.assertEqual(compact(turns, current, current.messages, header + 1, 1024, False), (2, 2))

    def test_only_touch_recent_pair_above_ceiling_and_only_retry_if_smaller(self):
        turns = [exchange(i, 3700) for i in range(2)]
        current = question()
        for linked in (True, False):
            self.assertEqual(compact(turns, current, current.messages, 0, 2400, linked), (0, 0))
            self.assertEqual(compact(turns, current, current.messages, 0, 3000, linked), (1, 1))
            self.assertEqual(compact(turns, current, current.messages, 0, 8500, linked), (2, 2))
        # A tiny turn costs more than the notice alone, but less than the added file instructions.
        current.full_from = 0
        args = ([exchange(0, 1)], current, current.messages, 0, 1000)
        self.assertEqual(compact(*args, linked=False, retry=True), (1, 1))
        self.assertEqual(compact(*args, linked=True, retry=True), (0, 0))


class AutoHistoryTests(unittest.TestCase):
    def test_selective_projection_and_every_address_use_the_original_bytes(self):
        _, failed, incomplete = records()
        turns = [failed, incomplete, *(batch(n) for n in (499, 500, 501, 600, 501))]
        turns[-1].status = "interrupted"
        turns[-1].messages[2:4] = reversed(turns[-1].messages[2:4])
        original = [t.to_json() for t in turns]
        for mode, count in (("auto", 3), ("placeholder", 10)):
            projected = model_history(turns, mode, len(turns), True)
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
                self.assertIn(f"turn {2 + index // 2} with read_history, scope tools", body)
                references += 1
            self.assertEqual(references, count)
            self.assertNotIn("read_history", str(model_history(turns, mode, len(turns))))
            self.assertEqual([t.to_json() for t in turns], original)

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
            ([plain, old, old, plain], 10000, 9000, 0, 3),
        ]:
            current = question(window)
            active = current.messages
            header = size - message_tokens(model_history(history, "full") + active)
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
        with patch.dict(a, finish_reason="length"):
            self.assertIsNone(_previous_size(old, 115))
        a["reasoning"]["original_bytes"] = 17
        self.assertEqual(_previous_size(old, 100), 5250 + 400 - 5 - 10)
        retained = sum(tokens(m["content"]) for m in turn_history(old, "auto", 0) if m["role"] == "tool")
        self.assertEqual(_saving(old, question(), 0), 1000 - retained)
        fallback = sum(tokens(m["content"]) for m in old.messages if m["role"] == "tool") - retained
        self.assertEqual(_saving(old, question(model="other"), 0), fallback)
        b["prior_reasoning_omitted"] = True
        self.assertEqual(_previous_size(old, 100), 5250 + 400 - 10)
        self.assertEqual(_saving(old, question(), 0), fallback)
        del b["prior_reasoning_omitted"]
        b["image"] = {"call_id": "c", "token_bound": 576}
        self.assertEqual(_saving(old, question(), 0), fallback)
        del b["image"]
        b["header_tokens"] += 1
        self.assertEqual(_saving(old, question(), 0), fallback)

    def test_rejected_duplicate_id_cannot_save_the_same_tokens_twice(self):
        old = batch(2500)
        saving = _saving(old, question(), 0)
        self.assertGreater(saving, 0)
        old.status = "interrupted"
        old.messages[-1] = {"role": "assistant", "content": "", "tool_calls": [PYTHON]}
        old.rounds[-1] = {"number": 2, "assistant_message": 4, "status": "failed",
                          "tools": [{"call_id": PYTHON["id"], "name": "bash"}]}
        self.assertEqual(_saving(old, question(), 0), saving)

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
        self.enterContext(patch("app.agent.tool_loop.HISTORY_TOOLS", True))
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
        self.window = 262144
        self.seed(1600)
        self.window = 8192
        traces, final = self.send(response("Compacted"))
        self.assertEqual(len(traces), 1)
        self.assertIn("turn 0 with read_history, scope tools", self.requests[-1]["messages"][2]["content"])
        self.assertNotIn(history_prompts.HISTORY_OMITTED, self.requests[-1]["messages"][0]["content"])
        self.assertNotIn("context_limit_tokens", self.requests[-1])
        self.assertEqual(self.requests[-1]["decoding"]["max_tokens"], 1024)
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        self.assertEqual((saved["full_from"], saved["context_window"]), (1, 8192))
        self.window = 32768
        self.send(response("Restored"))
        self.assertIn("12345", self.requests[-1]["messages"][2]["content"])
        self.assertNotIn("/chat.json", self.requests[-1]["instructions"])

    def test_last_round_cannot_start_another_context_retry(self):
        self.seed()
        limits = LIMITS.model_copy(update={"max_reply_rounds": 2})
        with patch("app.agent.tool_loop.LIMITS", limits):
            traces, final = self.send(response("Writing.", finish_reason="length", reasoning_text="Plan"), REFUSED)
        self.assertEqual(final["code"], "context_limit_exceeded")
        self.assertEqual(len(traces), 2)
        last = traces[-1]["exchange"]["request"]
        self.assertEqual(last["tool_choice"], "none")
        self.assertIn(reply_prompts.OUTPUT_CUT_OFF, last["messages"][-1]["content"])

    def test_dropping_the_cut_off_plan_preserves_the_auto_compaction_retry(self):
        self.seed()
        _, final = self.send(
            response("Writing.", finish_reason="length", reasoning_text="Plan"),
            REFUSED, REFUSED, response("Recovered"),
        )
        self.assertEqual(final["type"], "done")
        first, shorter, compacted = [request["messages"] for request in self.requests[-3:]]
        self.assertEqual(first[-2]["reasoning_content"], "Plan")
        self.assertNotIn("reasoning_content", shorter[-2])
        self.assertEqual(shorter[-2:], compacted[-2:])
        self.assertIn("turn 0 with read_history, scope tools", compacted[2]["content"])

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
        self.assertIn("turn 0 with read_history, scope tools", retry["request"]["messages"][2]["content"])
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

    def test_retry_shows_only_a_notice_and_preserves_original_turns(self):
        for state in ("available", "off"):
            linked = state == "available"
            with self.subTest(state=state):
                self.path = self.chat()
                self.set_settings(self.path, "auto", state != "off")
                _, original = self.send(response("7" * 2200))
                traces, final = self.send(REFUSED, response("Recovered"))
                self.assertEqual(final["type"], "done")
                retry = traces[-1]["exchange"]
                self.assertEqual(retry["metadata"]["history_messages"], 0)
                self.assertEqual(retry["metadata"]["transcript"]["state"], state)
                system, user = retry["request"]["messages"]
                self.assertEqual(system["role"], "system")
                self.assertNotIn("Earlier conversation", system["content"])
                self.assertEqual(user["role"], "user")
                notice = history_prompts.HISTORY_OMITTED if linked else history_prompts.HISTORY_UNAVAILABLE
                self.assertEqual(user["content"], notice + "Question")
                self.assertEqual("read_history" in [t["function"]["name"] for t in retry["request"]["tools"]], linked)
                app.state.conversations.clear()
                saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
                self.assertEqual((saved["placeholder_from"], saved["full_from"]), (1, 1))
                self.assertEqual(saved["messages"][0]["content"], "Question")
                old = self.client.get(f"{self.path}/turns/{original['turn_id']}").json()
                self.assertEqual(old["messages"][1]["content"], "7" * 2200)
                self.send(response("Next"))
                self.assertEqual(self.requests[-1]["messages"][0], user)
                self.assertEqual(self.requests[-1]["messages"][-1]["content"], "Question")

    def test_read_history_after_compaction_and_reopening(self):
        answer = "Kluis 73. " + "7" * 2200
        self.send(response(answer))
        search = response(tool_calls=[call("s", "search_history", queries=["kluis"])])
        lookup = response(tool_calls=[call("h", "read_history", from_turn=0, to_turn=0)])
        for prefix in ((REFUSED,), ()):
            _, final = self.send(*prefix, search, lookup, response("73"))
            found = json.loads(self.requests[-2]["messages"][-1]["content"])
            self.assertEqual(found["matches"][0]["position"], 0)
            self.assertEqual(final["type"], "done")
            result = json.loads(self.requests[-1]["messages"][-1]["content"])
            question, start = result["matches"]
            self.assertEqual(question, {"position": 0, "role": "user", "text": "Question"})
            self.assertTrue(result["truncated"] and start["truncated"])
            self.assertTrue(start["text"].startswith("Kluis 73."))
            self.assertEqual(result["next_offset"], len(question["text"]) + len(start["text"]))
            app.state.conversations.clear()
        self.runner.run.assert_not_called()

    def test_read_large_bash_result_from_auto_placeholder(self):
        text = "7" * 8000
        self.window = 262144
        self.runner.run.return_value = ProgramResult(text)
        _, original = self.send(response(tool_calls=[PYTHON]), response("Done"))
        self.window = 8192
        lookup = call("h", "read_history", from_turn=0, to_turn=0, scope="tools")
        traces, final = self.send(response(tool_calls=[lookup]), response("Found"))
        self.assertEqual(final["type"], "done")
        self.assertIn("turn 0 with read_history, scope tools", traces[0]["exchange"]["request"]["messages"][2]["content"])
        result = json.loads(self.requests[-1]["messages"][-1]["content"])
        self.assertTrue(result["truncated"])
        command, output = result["matches"]
        self.assertEqual((command["role"], output["role"]), ("call", "result"))
        turn = self.client.get(f"{self.path}/turns/{original['turn_id']}").json()
        saved = turn["messages"][2]["content"]
        self.assertEqual(json.loads(saved)["stdout"], text)
        self.assertTrue(saved.startswith(output["text"]))
        self.assertEqual(result["next_offset"], len(command["text"]) + len(output["text"]))
        app.state.conversations.clear()
        follow = call("h2", "read_history", from_turn=0, to_turn=0, scope="tools", offset=result["next_offset"])
        _, final = self.send(response(tool_calls=[follow]), response("Next page"))
        self.assertEqual(final["type"], "done")
        page = json.loads(self.requests[-1]["messages"][-1]["content"])
        self.assertEqual(page["total_matches"], 2)
        self.assertEqual(page["matches"][0]["role"], "result")
        self.assertTrue(saved[len(output["text"]):].startswith(page["matches"][0]["text"]))

    def test_retry_can_drop_a_turn_with_an_omitted_tool_result(self):
        self.window = 262144
        self.seed(1600)
        self.window = 8192
        traces, final = self.send(REFUSED, response("Recovered"))
        first, retry = [trace["exchange"] for trace in traces]
        self.assertIn("turn 0 with read_history, scope tools", first["request"]["messages"][2]["content"])
        self.assertEqual(retry["metadata"]["history_messages"], 0)
        self.assertEqual(retry["request"]["messages"][1]["content"], history_prompts.HISTORY_OMITTED + "Question")
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        self.assertEqual((saved["placeholder_from"], saved["full_from"]), (1, 1))

    def test_notice_stays_stable_when_file_tools_close(self):
        self.send(response("7" * 8500))
        self.window = 8192

        def finish(*args, **kwargs):
            self.runner.available = False
            return self.runner.run.return_value

        self.runner.run.side_effect = finish
        traces, final = self.send(response(tool_calls=[PYTHON]), response("Done"))
        self.assertEqual(final["type"], "done")
        first, last = [trace["exchange"] for trace in traces]
        self.assertEqual(traces[1]["reuse"], len(first["request"]["messages"]))
        self.assertEqual(first["request"]["messages"][1]["content"], history_prompts.HISTORY_OMITTED + "Question")
        self.assertEqual(last["metadata"]["transcript"]["state"], "available")
        self.assertEqual(last["request"]["instructions"], first["request"]["instructions"])
        self.assertEqual(last["request"]["tools"], first["request"]["tools"])
        self.assertEqual(last["request"]["messages"][-1]["role"], "tool")
        self.assertNotIn("chat_json", self.runner.run.await_args.kwargs)

    @patch("app.upstreams.llm.client.LLMPool.selector_window", side_effect=TimeoutError("private detail"))
    def test_selection_timeout_is_visible_only_on_the_affected_round(self, window):
        self.send(response("7" * 23500))
        self.send(response("Second"))
        self.send(response("Third"))
        traces, final = self.send(response(tool_calls=[PYTHON]), response("Done"))
        self.assertEqual(final["type"], "done")
        window.assert_awaited_once()
        app.state.conversations.clear()
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        for first, last in (saved["rounds"], [trace["exchange"]["metadata"] for trace in traces]):
            self.assertEqual(first["selection_error"], "timeout")
            self.assertNotIn("selection_error", last)
        self.assertNotIn("private detail", str((traces, saved)))

    @patch("app.upstreams.llm.client.LLMPool.selector_window", return_value=32768)
    @patch("app.upstreams.llm.client.LLMPool.select_positions", return_value=[0])
    def test_select_once_and_reuse_after_reopen_and_access_change(self, select, window):
        long_answer = "Opening.\n\n" + "7" * 23500 + "\n\nClosing."
        _, original = self.send(response(long_answer))
        self.send(response("Second"))
        self.send(response("Third"))
        select.assert_not_awaited()
        traces, final = self.send(response(tool_calls=[PYTHON]), response("Done"))
        self.assertEqual(final["type"], "done")
        first = traces[0]["exchange"]
        self.assertEqual(first["metadata"]["history_messages"], 6)
        history = first["request"]["messages"][:6]
        self.assertEqual(history[0]["content"], history_prompts.HISTORY_OMITTED + history_prompts.HISTORY_START + "Question")
        self.assertIn("Opening.\n\n[Middle omitted. See turn 0 with read_history.]", history[1]["content"])
        self.assertTrue(history[1]["content"].endswith("Closing."))
        self.assertEqual(history[2], {"role": "user", "content": history_prompts.HISTORY_END + "Question"})
        self.assertEqual([m["content"] for m in history[3::2]], ["Second", "Third"])
        self.assertEqual(traces[1]["reuse"], 8)
        def saved(turn):
            return self.client.get(f"{self.path}/turns/{turn['turn_id']}").json()
        self.assertEqual(saved(final)["selection"], {"positions": [0], "shortened_before": 1})
        self.assertNotIn("selection", saved(original))
        self.assertEqual(saved(original)["messages"][1]["content"], long_answer)
        app.state.conversations.clear()
        _, follow = self.send(response("Again"))
        self.assertEqual(self.requests[-1]["messages"][:6], history)
        self.assertNotIn("selection", saved(follow))
        self.set_settings(self.path, "auto", False)
        app.state.conversations.clear()
        self.send(response("Private"))
        self.assertIn("[Middle omitted.]", self.requests[-1]["messages"][1]["content"])
        self.assertNotIn("/chat.json", str(self.requests[-1]))
        window.assert_awaited_once()
        select.assert_awaited_once()
        self.assertEqual(len(json.loads(select.await_args.args[1].split("\n\n")[0])), 1)

        # A rejection that moves the cut again cannot reuse the narrower selection.
        traces, final = self.send(REFUSED, response("Recovered"))
        self.assertEqual(final["type"], "done")
        self.assertIn(history_prompts.HISTORY_START, traces[0]["exchange"]["request"]["messages"][0]["content"])
        self.assertNotIn(history_prompts.HISTORY_START, self.requests[-1]["messages"][0]["content"])
        self.assertNotIn("selection", saved(final))
        self.assertGreater(saved(final)["placeholder_from"], 1)
        select.assert_awaited_once()

    def test_each_call_can_retry_once_in_the_same_turn(self):
        self.window = 262144
        self.seed(1600)
        self.seed()
        self.window = 32768
        _, final = self.send(REFUSED, response(tool_calls=[PYTHON]), REFUSED, response("Recovered"))
        self.assertEqual(final["type"], "done")
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        self.assertEqual([r["status"] for r in saved["rounds"]], ["context_limit_exceeded", "completed"] * 2)
        self.assertEqual(saved["full_from"], 2)
        self.runner.run.assert_awaited_once()

    def test_context_retry_preserves_final_answer_retry_without_repeating_the_tool(self):
        self.seed()
        with patch("app.agent.tools.bash.LIMITS", budget(1)):
            traces, final = self.send(response(tool_calls=[PYTHON]), response(finish_reason="stop"),
                                      REFUSED, response("Recovered"))
        self.assertEqual(final["type"], "done")
        saved = self.client.get(f"{self.path}/turns/{final['turn_id']}").json()
        self.assertEqual([r["status"] for r in saved["rounds"]],
                         ["completed", "failed", "context_limit_exceeded", "completed"])
        self.assertEqual([t["round"] for t in traces], [1, 2, 3, 4])
        for request in self.requests[-2:]:
            self.assertEqual(request["tool_choice"], "none")
            self.assertIn(reply_prompts.FINAL_RETRY, request["messages"][-1]["content"])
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
