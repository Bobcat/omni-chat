import json
import unittest
from unittest.mock import Mock, patch

from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.agent.tools.contract import ToolError
from app.agent.tools.history import History
from app.config import ChatSettings
from test_chat_json import records
from test_tool_history import call


class ReadHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.history = History(tuple(records()), lambda: True)
        self.search, self.read = self.history.tools()

    async def lookup(self, handler, **args):
        return await handler.prepare(json.dumps(args), tool={}, users=None).timed_run({})

    async def test_search_is_literal_and_keeps_original_positions_and_roles(self):
        found = await self.lookup(self.search, queries=["ÉÉN", "[17]", "één"])
        self.assertEqual([(m["position"], m["role"]) for m in found["matches"]],
                         [(0, "user"), (0, "assistant"), (2, "user")])
        self.assertEqual(found["total_matches"], 3)
        self.assertEqual((await self.lookup(self.search, queries=[".*", "Café"]))["matches"], [])
        self.assertEqual((await self.lookup(self.search, queries=["α"], scope="all"))["matches"], [])
        self.assertEqual((await self.lookup(self.search, queries=["bash"], scope="tools"))["total_matches"], 2)

    async def test_read_inclusive_range_excludes_failures_and_private_metadata(self):
        result = await self.lookup(self.read, from_turn=1, to_turn=2)
        self.assertEqual(result, {
            "matches": [{"position": 2, "user": 'Is "één" hier?\n🐈', "assistant": "Half", "status": "interrupted"}],
            "total_matches": 1, "truncated": False,
        })
        result = await self.lookup(self.read, from_turn=0, to_turn=0, scope="tools")
        row, = result["matches"]
        self.assertEqual(set(row), {"position", "tools"})
        self.assertIn("Café", row["tools"][1]["content"])
        self.assertNotIn("private lang", str(row))
        self.assertEqual((await self.lookup(self.read, from_turn=3, to_turn=999))["matches"], [])

    async def test_bounded_utf8_results_and_short_snippets(self):
        self.history.turns[0].messages[0] = {"role": "user", "content": "🐈" * 3200 + "end"}
        result = await self.lookup(self.read, from_turn=0, to_turn=2)
        self.assertEqual(result, {"matches": [], "total_matches": 2, "truncated": True, "oversized_turn": 0})
        result = await self.lookup(self.search, queries=["END"], scope="user")
        self.assertEqual(result["matches"][0]["text"], "🐈" * 197 + "end")
        self.history.turns *= 50
        result = await self.lookup(self.search, queries=["END"], scope="user")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["total_matches"], 50)
        self.assertLessEqual(len(json.dumps(result["matches"], ensure_ascii=False).encode()), 12 * 1024)

    async def test_snippets_keep_long_literals_after_expanding_case_folds(self):
        needle = "A" * 200
        self.history.turns[0].messages[0] = {"role": "user", "content": "ß" * 300 + needle + "z" * 300}
        result = await self.lookup(self.search, queries=[needle.lower()])
        self.assertEqual(result["matches"][0]["text"], needle)

    def test_invalid_calls_are_recoverable_and_share_the_budget(self):
        for index, invalid in enumerate((
            ('[]', '{"queries":[]}', '{"queries":[1]}', '{"queries":[" "]}', '{"queries":["x"],"scope":"debug"}',
             '{"queries":["one"],"queries":["two"]}', json.dumps({"queries": ["a"] * 9}),
             json.dumps({"queries": ["z" * 201]})),
            ('{}', '{"from_turn":true,"to_turn":1}', '{"from_turn":-1,"to_turn":0}', '{"from_turn":2,"to_turn":1}',
             '{"from_turn":1,"to_turn":1,"chat_id":1}', '{"from_turn":1,"to_turn":1,"queries":["x"]}'),
        )):
            for args in invalid:
                with self.subTest(args=args), self.assertRaises(ToolError):
                    History((), lambda: True).tools()[index].prepare(args, tool={}, users=None)
        self.history.remaining = 1
        with self.assertRaises(ToolError):
            self.search.prepare("invalid", tool={}, users=None)
        with self.assertRaisesRegex(ToolError, "No more history"):
            self.read.prepare("{}", tool={}, users=None)

    @patch("app.agent.tool_loop.HISTORY_TOOLS", True)
    async def test_parallel_requests_share_the_limit_and_keep_results_in_order(self):
        async def stream(messages, **kwargs):
            if messages[-1]["role"] == "user":
                yield [call("s", "search_history", queries=["één"]),
                       call("r", "read_history", from_turn=0, to_turn=0)]
            else:
                self.assertEqual([m["tool_call_id"] for m in messages[-2:]], ["s", "r"])
                self.assertEqual(json.loads(messages[-2]["content"])["total_matches"], 2)
                self.assertIn("No more history", messages[-1]["content"])
                yield "Done"

        chat = Conversation(records(), model="local")
        history = History(tuple(chat.turns), lambda: True, remaining=1)
        settings = ChatSettings(tool_history_mode="none", transcript_access=True)
        async for event in chat.reply(Mock(stream_reply=stream), "één", handlers=history.tools(), settings=settings):
            pass
        self.assertEqual(event["type"], "done")
        self.assertEqual(history.remaining, 0)

    async def test_loss_of_ownership_before_or_during_lookup(self):
        for checks in ([False], [True, False]):
            self.history.owned = Mock(side_effect=checks)
            with self.assertRaisesRegex(ToolError, "no longer available"):
                await self.lookup(self.read, from_turn=0, to_turn=2)

    @patch("app.agent.tool_loop.HISTORY_TOOLS", True)
    async def test_text_and_voice_can_search_then_read_without_files_or_bash(self):
        async def stream(messages, *, tools, **kwargs):
            self.assertEqual([t["function"]["name"] for t in tools], ["search_history", "read_history"])
            if messages[-1]["role"] == "user":
                yield [call("s", "search_history", queries=["Café"], scope="all")]
            else:
                body = json.loads(messages[-1]["content"])
                match, = body["matches"]
                self.assertEqual(match["position"], 0)
                if messages[-1]["tool_call_id"] == "s":
                    self.assertEqual(body["history_calls_remaining"], 5)
                    self.assertEqual(match["role"], "result")
                    yield [call("r", "read_history", from_turn=0, to_turn=0, scope="all")]
                else:
                    self.assertEqual(body["history_calls_remaining"], 4)
                    self.assertIn("Café", match["tools"][1]["content"])
                    self.assertNotIn("reasoning", str(match))
                    yield "Found"

        for spoken in (True, False):
            chat = Conversation(records(), model="local", temporary=True)
            tools = select_reply_tools(None, owner="guest", history=History(tuple(chat.turns), lambda: True))
            settings = ChatSettings(tool_history_mode="minimal", transcript_access=True)
            async for event in chat.reply(Mock(stream_reply=stream), "Café?", handlers=tools,
                                          spoken=spoken, settings=settings):
                pass
            self.assertEqual(event["type"], "done")
            self.assertEqual([t["name"] for t in chat.turns[-1].tool_activity], ["search_history", "read_history"])
            self.assertNotIn("history_calls_remaining", chat.turns[-1].messages[2]["content"])
