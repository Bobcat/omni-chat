"""Auto selects positions locally and projects original messages without rewriting the chat."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, call, patch

import httpx

from app.agent.history.compaction import Plan, compact, fit_selection
from app.agent.history.render import model_history, selected_history
from app.agent.history.selection import _batches, select_history
from app.agent.history.tokens import message_tokens, prose_tokens
from app.agent.prompts import history as prompts
from app.chats.turns import ChatTurn
from app.upstreams.llm.client import LLMPool, PoolError
from test_chat_json import records
from test_compaction import batch, exchange, question


class SelectionTests(unittest.TestCase):
    def test_large_recent_results_do_not_displace_thirty_older_questions(self):
        active = question(32768)
        for size in (40000, 60000):
            turns = [exchange(i, 180) for i in range(30)] + [batch(size), batch(size)]
            plan = compact(turns, active, active.messages, 800, 8192, True)
            self.assertEqual(plan.bounds, (0, 32))
            history = model_history(turns, "auto", 32, True)
            self.assertEqual([m["content"] for m in history if m["role"] == "user"], [t.user for t in turns])
            self.assertIn("turn 31 with read_history, scope tools", str(history))
            self.assertFalse(plan.rooms)

    def test_keep_latest_result_when_shortening_its_predecessor_makes_room(self):
        turns = [exchange(i, 330) for i in range(36)] + [batch(40000), batch(9000)]
        active = question(32768)
        active.messages[0]["content"] = "Maak daar een grafiek van"
        for linked in (False, True):
            plan = compact(turns, active, active.messages, 800, 8192, linked)
            cut, full = plan.bounds
            self.assertEqual(full, 37)
            self.assertGreater(max(plan.rooms.values()), 0)
            history = model_history(turns, "auto", full, linked, cut)
            self.assertNotIn(turns[-2].messages[3], history)
            self.assertIn(turns[-1].messages[3], history)

    def test_oldest_first_keep_users_then_drop_pairs_and_restore_pointers(self):
        turns = [exchange(i, 20) for i in range(4)]
        for t in turns:
            t.messages[1]["content"] = "First.\n\n" + "middle " * 300 + "\n\nLast."
        original = [t.to_json() for t in turns]
        cut, saved = fit_selection(turns, range(4), {4: 850})
        self.assertEqual(cut, 4)
        self.assertEqual(saved, {"positions": [0, 1, 2, 3], "shortened_before": 3})
        for access in (True, False):
            messages = selected_history(turns, saved, access)
            self.assertLessEqual(message_tokens(messages, prose_tokens), 850)
            self.assertEqual(len(messages), 8)
            self.assertEqual(messages[0]["content"], prompts.HISTORY_START + turns[0].user)
            self.assertIn("First.", messages[1]["content"])
            self.assertIn("Last.", messages[1]["content"])
            self.assertNotIn("middle", messages[1]["content"])
            self.assertIn("middle", messages[-1]["content"])
            self.assertEqual("turn 0 with read_history" in str(messages), access)
        turns[0].messages[0]["content"] += "a" * 3000
        _, small = fit_selection(turns, range(4), {4: 400})
        self.assertEqual(small["positions"], [1, 2, 3])
        self.assertTrue(turns[0].user.endswith("a" * 3000))
        turns[0].messages[0]["content"] = "Question 0"
        self.assertEqual([t.to_json() for t in turns], original)

    def test_use_only_the_space_needed_within_the_target(self):
        turns = [exchange(i, 30) for i in range(7)]
        rooms = {3: 0, 4: 130, 5: 290}
        self.assertEqual(fit_selection(turns, set(), rooms), (3, {"positions": [], "shortened_before": 0}))
        cut, saved = fit_selection(turns, {0, 4}, rooms)
        self.assertEqual((cut, saved["positions"]), (4, [0]))
        cut, saved = fit_selection(turns, {0, 1, 3}, rooms)
        self.assertEqual((cut, saved["positions"]), (5, [0, 1, 3]))

    def test_picks_still_in_recent_history_cost_nothing_at_that_cut(self):
        turns = [exchange(i, size) for i, size in enumerate([220, 220, 220, 1950, 1950])]
        for picks in (range(3), range(5)):
            self.assertEqual(fit_selection(turns, picks, {3: 1000, 4: 2588, 5: 4096}),
                             (3, {"positions": [0, 1, 2], "shortened_before": 0}))

    def test_batch_overlap_skips_failed_turns_and_never_sends_raw_results(self):
        first, failed, interrupted = records()
        turns = [first, failed, interrupted, exchange(3, 60), exchange(4, 60)]
        rows = list(_batches(turns, 2, len(turns), 32768))[0]
        self.assertEqual(list(rows), [0, 2, 3, 4])
        self.assertEqual(json.loads(rows[0]), {
            "position": 0, "user": first.user, "answer": "Ja [17].", "truncated": True,
            "uploads": ["café.txt"], "tools": ["web_search (succeeded)", "bash (succeeded)"],
        })
        self.assertEqual(json.loads(rows[2]), {"position": 2, "user": interrupted.user, "interrupted": True})
        batches = list(_batches([exchange(i) for i in range(260)], 0, 260, 32768))
        self.assertEqual([len(b) for b in batches], [128, 128, 6])
        self.assertEqual(set(batches[0]) & set(batches[1]), {127})

    def test_long_reader_history_splits_at_the_selectors_window(self):
        turns = [exchange(i, 12500) for i in range(6)]
        for turn in turns:
            turn.rounds = [{"assistant_message": 1}]
        batches = list(_batches(turns, 1, 6, 32768))
        self.assertEqual([list(b) for b in batches], [[i, i + 1] for i in range(5)])
        turns[-1].messages[1]["content"] = "9" * 25000
        batches = list(_batches(turns, 1, 6, 32768))
        self.assertEqual(list(batches[-1]), [5])
        turns[2].messages[1]["content"] = "x" * 200000
        batches = list(_batches(turns, 1, 6, 32768))
        self.assertEqual(set().union(*batches), {0, 1, 3, 4, 5})

    def test_restore_only_the_matching_boundary_after_deletion_or_model_switch(self):
        turns = [exchange(i, 30) for i in range(7)]
        for i in (3, 4, 5, 6):
            t = turns[i]
            t.mode, t.context_window = "auto", 10000
            t.placeholder_from = t.full_from = 3 if i < 6 else 5
        turns[3].selection = {"positions": [0, 2], "shortened_before": 0}
        turns[5].status = "failed"
        turns = [ChatTurn(**json.loads(t.to_json())) for t in turns]
        def resume(model="first", window=10000):
            return compact(turns, question(window, model), [], 0, 1024, False).selection
        self.assertIsNone(resume())
        turns.pop()
        self.assertEqual(resume(), turns[3].selection)
        self.assertIsNone(resume("other"))
        self.assertIsNone(resume(window=20000))
        turns[4].model = "other"
        self.assertIsNone(resume("other"))
        turns[4].model = "first"
        turns[4].mode = "full"
        self.assertIsNone(resume())


class LocalSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.entry = dict(name="fixed", is_loaded=True, context_limit_tokens=32768, resolved_backend="vllm_serve",
                          capabilities=dict(modalities=["text"], multi_turn=True, tool_calling=True,
                                            thinking_modes=["disabled"], response_formats=["json_schema"]))
        self.result = dict(model="fixed", metrics={"engine_finish_reason": "stop"}, output_text='{"positions":[2,0]}')

        def handler(req):
            if req.url.path == "/v1/admin/models":
                return httpx.Response(200, json={"models": [self.entry]})
            self.assertEqual(req.url.path, "/v1/responses")
            self.requests.append(json.loads(req.content))
            return httpx.Response(200, json=self.result)

        client = httpx.AsyncClient(base_url="http://pool.test", transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        self.pool = LLMPool(client, "fixed")
        self.turns = [exchange(i, 30) for i in range(6)]
        self.plan = Plan((3, 3), rooms={3: 700})

    async def test_only_local_off_with_overlap_and_union_in_source_order(self):
        self.plan.source = self.turns[2]
        self.turns[2].placeholder_from = 2
        self.turns[2].selection = {"positions": [0, 1], "shortened_before": 0}
        self.result["output_text"] = '{"positions":[2,1]}'
        kept = await select_history(self.pool, self.turns, self.plan, False)
        self.assertEqual(kept["positions"], [0, 1, 2])
        [request] = self.requests
        self.assertFalse(request["allow_remote"] or request["stream"])
        self.assertEqual(request["thinking"], "disabled")
        self.assertEqual(request["model"], "fixed")
        self.assertEqual(request["response_format"]["type"], "json_schema")
        self.assertNotIn("tools", request)
        self.assertEqual([r["position"] for r in json.loads(request["input"].split("\n\n")[0])], [1, 2])
        self.turns[3].placeholder_from = 3
        self.turns[3].selection = kept
        for plan in (Plan((0, 2)), Plan((3, 3), self.turns[3])):
            self.assertEqual(await select_history(self.pool, self.turns, plan, False), plan.selection)
        self.assertEqual(len(self.requests), 1)

    async def test_next_cut_recovers_previous_picks_and_rechecks_the_gap(self):
        turns = [exchange(i, 30 if i in (1, 6) else 1000) for i in range(32)]
        for i, cut in ((10, 8), (20, 17), (31, 17)):
            turns[i].mode, turns[i].context_window = "auto", 10000
            turns[i].placeholder_from = turns[i].full_from = cut
        turns[10].selection = {"positions": [1, 6], "shortened_before": 0}
        self.result["output_text"] = '{"positions":[]}'
        for model in ("first", "other"):
            plan = compact(turns, question(model=model), [], 200, 1024, False)
            self.assertIsNone(plan.selection)
            self.assertGreater(plan.bounds[0], 17)
            kept = await select_history(self.pool, turns, plan, False)
            self.assertEqual(kept["positions"], [1, 6])
            rows = json.loads(self.requests[-1]["input"].split("\n\n")[0])
            self.assertEqual([r["position"] for r in rows], list(range(7, max(plan.rooms))))

    async def test_each_batch_gets_its_own_deadline(self):
        turns = self.turns * 24
        plan = Plan((140, 140), rooms={140: 4000})
        with patch.object(self.pool, "select_positions", side_effect=[[0], [139]]), \
                patch("app.agent.history.selection.asyncio.timeout", wraps=asyncio.timeout) as deadline:
            kept = await select_history(self.pool, turns, plan, False)
        self.assertEqual(kept["positions"], [0, 139])
        self.assertEqual(deadline.call_args_list, [call(3), call(3)])

    async def test_empty_selection_also_marks_how_far_gemma_read(self):
        self.result["output_text"] = '{"positions":[]}'
        saved = self.turns[3]
        saved.placeholder_from = saved.full_from = 3
        saved.selection = await select_history(self.pool, self.turns, self.plan, False)
        self.assertIsNone(self.plan.selection_error)
        saved = ChatTurn(**json.loads(saved.to_json()))
        self.assertEqual(selected_history(self.turns, saved.selection, True), [])
        await select_history(self.pool, self.turns, Plan((5, 5), saved, {5: 700}), False)
        rows = json.loads(self.requests[-1]["input"].split("\n\n")[0])
        self.assertEqual([r["position"] for r in rows], [2, 3, 4])

    async def test_refuse_missing_unverified_and_remote_models_without_a_generation(self):
        self.pool.temporary_models = ["other"]
        self.assertIsNone(await select_history(self.pool, self.turns, self.plan, True))
        self.assertEqual(self.plan.selection_error, "selector_unavailable")
        for setting in ({"is_loaded": False}, {"resolved_backend": "openai_remote"}, {"context_limit_tokens": 10}):
            with patch.dict(self.entry, setting):
                self.assertIsNone(await select_history(self.pool, self.turns, self.plan, False))
                reason = "selector_window_too_small" if "context_limit_tokens" in setting else "selector_unavailable"
                self.assertEqual(self.plan.selection_error, reason)
        self.assertFalse(self.requests)

    async def test_invalid_or_incomplete_selection_is_discarded(self):
        with patch.dict(self.result, output_text='{"positions":[0,3]}'):
            self.assertIsNone(await select_history(self.pool, self.turns, self.plan, False))
            self.assertEqual(self.plan.selection_error, "invalid_positions")
        for value in ("{}", "[]", "no", '{"positions":[true]}', '{"positions":[1,1]}',
                      '{"positions":[1],"text":"made up"}'):
            with patch.dict(self.result, output_text=value):
                self.assertIsNone(await select_history(self.pool, self.turns, self.plan, False))
                self.assertEqual(self.plan.selection_error, "pool_error")
        for change in ({"model": "other"}, {"reasoning_text": "unexpected"},
                       {"metrics": {"engine_finish_reason": "length"}}):
            with patch.dict(self.result, change):
                self.assertIsNone(await select_history(self.pool, self.turns, self.plan, False))

    async def test_timeout_or_late_error_loses_the_whole_update_and_stop_propagates(self):
        turns = self.turns * 24
        for failure in (TimeoutError(), PoolError(), asyncio.CancelledError()):
            plan = Plan((140, 140), rooms={140: 4000})
            select = AsyncMock(side_effect=[[0], failure])
            with patch.object(self.pool, "select_positions", select):
                if isinstance(failure, asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        await select_history(self.pool, turns, plan, False)
                    self.assertIsNone(plan.selection_error)
                else:
                    self.assertIsNone(await select_history(self.pool, turns, plan, False))
                    self.assertEqual(plan.selection_error, "timeout" if isinstance(failure, TimeoutError) else "pool_error")
            self.assertEqual(select.await_count, 2)
