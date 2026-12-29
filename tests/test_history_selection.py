"""Auto selects positions locally and projects original messages without rewriting the chat."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import prompts
from app.conversation.compaction import Plan, compact, fit_selection, message_tokens, prose_tokens, selected_history
from app.conversation.controller import Conversation
from app.conversation.model import ChatJSON, ChatTurn
from app.conversation.selection import _batches, select_history
from app.upstreams.llm.client import LLMPool, PoolError
from test_chat_json import records
from test_compaction import batch, exchange, question


class SelectionTests(unittest.TestCase):
    def test_large_recent_results_do_not_displace_thirty_older_questions(self):
        turns = [exchange(i, 100) for i in range(30)] + [batch(60000), batch(60000)]
        active = question(32768)
        plan = compact(turns, active, active.messages, 800, 8192, True)
        self.assertEqual(plan.bounds, (0, 32))
        history = Conversation(turns)._model_history("auto", 32, True)
        self.assertEqual([m["content"] for m in history if m["role"] == "user"], [t.user for t in turns])
        self.assertIn("turns[31].messages[3]", str(history))
        self.assertFalse(plan.rooms)

    def test_oldest_first_keep_users_then_drop_pairs_and_restore_pointers(self):
        turns = [exchange(i, 20) for i in range(4)]
        for t in turns:
            t.messages[1]["content"] = "First.\n\n" + "middle " * 300 + "\n\nLast."
        original = ChatJSON(turns).render()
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
            self.assertEqual("/chat.json at turns[0]" in str(messages), access)
        turns[0].messages[0]["content"] += "a" * 3000
        _, small = fit_selection(turns, range(4), {4: 400})
        self.assertEqual(small["positions"], [1, 2, 3])
        self.assertTrue(turns[0].user.endswith("a" * 3000))
        turns[0].messages[0]["content"] = "Question 0"
        self.assertEqual(ChatJSON(turns).render(), original)

    def test_use_only_the_space_needed_within_the_target(self):
        turns = [exchange(i, 30) for i in range(7)]
        rooms = {3: 0, 4: 130, 5: 290}
        self.assertEqual(fit_selection(turns, set(), rooms), (3, None))
        cut, saved = fit_selection(turns, {0, 4}, rooms)
        self.assertEqual((cut, saved["positions"]), (4, [0]))
        cut, saved = fit_selection(turns, {0, 1, 3}, rooms)
        self.assertEqual((cut, saved["positions"]), (5, [0, 1, 3]))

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
        with self.assertRaises(ValueError):
            list(_batches(turns, 1, 6, 32768))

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
        self.plan.since = 2
        self.plan.selection = {"positions": [0, 1], "shortened_before": 0}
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
        for plan in (Plan((0, 2)), Plan((3, 3), kept, 3)):
            self.assertEqual(await select_history(self.pool, self.turns, plan, False), plan.selection)
        self.assertEqual(len(self.requests), 1)

    async def test_refuse_missing_unverified_and_remote_models_without_a_generation(self):
        self.pool.temporary_models = ["other"]
        self.assertIsNone(await select_history(self.pool, self.turns, self.plan, True))
        for setting in ({"is_loaded": False}, {"resolved_backend": "openai_remote"}, {"context_limit_tokens": 10}):
            with patch.dict(self.entry, setting):
                self.assertIsNone(await select_history(self.pool, self.turns, self.plan, False))
        self.assertFalse(self.requests)

    async def test_invalid_or_incomplete_selection_is_discarded(self):
        for value in ("{}", "[]", "no", '{"positions":[true]}', '{"positions":[1,1]}',
                      '{"positions":[0,3]}', '{"positions":[1],"text":"made up"}'):
            with patch.dict(self.result, output_text=value):
                self.assertIsNone(await select_history(self.pool, self.turns, self.plan, False))
        for change in ({"model": "other"}, {"reasoning_text": "unexpected"},
                       {"metrics": {"engine_finish_reason": "length"}}):
            with patch.dict(self.result, change):
                self.assertIsNone(await select_history(self.pool, self.turns, self.plan, False))

    async def test_timeout_or_late_error_loses_the_whole_update_and_stop_propagates(self):
        turns = self.turns * 24
        plan = Plan((140, 140), rooms={140: 4000})
        for failure in (TimeoutError(), PoolError(), asyncio.CancelledError()):
            select = AsyncMock(side_effect=[[0], failure])
            with patch.object(self.pool, "select_positions", select):
                if isinstance(failure, asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        await select_history(self.pool, turns, plan, False)
                else:
                    self.assertIsNone(await select_history(self.pool, turns, plan, False))
            self.assertEqual(select.await_count, 2)
