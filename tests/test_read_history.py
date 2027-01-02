import json
import unittest
from unittest.mock import Mock, patch

from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.agent.tools.contract import ToolError
from app.agent.tools.history import History
from app.chats.turns import ChatTurn
from app.config import ChatSettings
from test_chat_json import records
from test_tool_history import call


class ReadHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.history = History(tuple(records()), lambda: True)
        self.search, self.read = self.history.tools()

    async def lookup(self, handler, **args):
        return await handler.prepare(json.dumps(args), tool={}, users=None).timed_run({})

    async def test_search_ranks_whole_phrases_once_per_turn_within_scope(self):
        self.history.turns = tuple(ChatTurn([{"role": "user", "content": user},
                                             {"role": "assistant", "content": answer}], "test")
                                   for user, answer in [
                                       ("belasting", "bel"),
                                       ("bel bel", "bel"),
                                       ("Straße", "bel"),
                                       ("bel en café, noir", "belasting"),
                                       ("bel café", "noir"),
                                       ("bel en cafe noir", "OK"),
                                   ])
        queries = ["bel", "BEL!", "STRASSE", "café noir", "café-noir"]
        rows = (await self.lookup(self.search, queries=queries))["matches"]
        self.assertEqual([r["position"] for r in rows], [2, 2, 3, 3, 0, 0, 1, 1, 4, 5])
        self.assertEqual([r["role"] for r in rows[:2]], ["user", "assistant"])
        rows = (await self.lookup(self.search, queries=queries, scope="user"))["matches"]
        self.assertEqual([r["position"] for r in rows], [3, 1, 2, 4, 5, 0])
        rows = (await self.lookup(self.search, queries=[","], scope="assistant"))["matches"]
        self.assertEqual(rows, [])
        rows = (await self.lookup(self.search, queries=[","], scope="user"))["matches"]
        self.assertEqual([r["position"] for r in rows], [3])

    async def test_tool_ranking_respects_json_escapes_and_ignores_nested_history(self):
        first, _, last = self.history.turns
        first.messages[1]["tool_calls"] = [call("s", "read_history", from_turn=0, to_turn=0),
                                           call("p", "bash", command="belasting")]
        first.messages[2]["content"] = '{"text":"bel"}'
        first.messages[3]["content"] = '{"stdout":"opbellen"}'
        last.messages.append({"role": "tool", "tool_call_id": "x"})
        for command, output in [("echo\ntest\tbel", "opbellen"), ("belasting", r"\u0020bel")]:
            last.messages[1]["tool_calls"] = [call("x", "bash", command=command)]
            last.messages[-1]["content"] = '{"stdout":"' + output + '"}'
            result = await self.lookup(self.search, queries=["bel"], scope="tools")
            self.assertEqual([m["position"] for m in result["matches"]], [2, 2, 0, 0])

    async def test_search_is_literal_and_keeps_original_positions_and_roles(self):
        found = await self.lookup(self.search, queries=["ÉÉN", "[17]", "één"])
        self.assertEqual([(m["position"], m["role"]) for m in found["matches"]],
                         [(0, "user"), (0, "assistant"), (2, "user")])
        self.assertEqual(found["total_matches"], 3)
        self.assertEqual((await self.lookup(self.search, queries=[".*", "Café"]))["matches"], [])
        self.assertEqual((await self.lookup(self.search, queries=["α"], scope="all"))["matches"], [])
        self.assertEqual((await self.lookup(self.search, queries=["bash"], scope="tools"))["total_matches"], 2)

    async def test_literal_tool_search_ignores_wrappers_and_history_copies(self):
        command = 'grep "foo bar"'
        stdout = '"total": 5\nC:\\pad'
        messages = self.history.turns[0].messages
        messages[1]["tool_calls"] = [call("s", "search_history", queries=["total"]),
                                     call("p", "bash", command=command),
                                     call("r", "read_history", from_turn=0, to_turn=0)]
        messages[2]["content"] = messages[3]["content"] = json.dumps({"stdout": stdout})
        messages.insert(4, {"role": "tool", "tool_call_id": "r", "content": messages[2]["content"]})
        for term, role in [(command, "call"), ('"total": 5', "result"), ("C:\\pad", "result"), ("5\nC", "result")]:
            result = await self.lookup(self.search, queries=[term], scope="all")
            self.assertEqual([m["role"] for m in result["matches"]], [role])
        result = await self.lookup(self.search, queries=["function", "search_history", "read_history"], scope="tools")
        self.assertEqual(result["matches"], [])
        result = await self.lookup(self.read, from_turn=0, to_turn=0, scope="tools")
        self.assertEqual([m["role"] for m in result["matches"]], ["call", "result"])

    async def test_read_inclusive_range_excludes_failures_and_private_metadata(self):
        result = await self.lookup(self.read, from_turn=1, to_turn=2)
        self.assertEqual(result, {
            "matches": [
                {"position": 2, "role": "user", "text": 'Is "één" hier?\n🐈', "status": "interrupted"},
                {"position": 2, "role": "assistant", "text": "Half", "status": "interrupted"},
            ],
            "total_matches": 2, "truncated": False,
        })
        result = await self.lookup(self.read, from_turn=0, to_turn=0, scope="tools")
        rows = result["matches"]
        self.assertEqual([m["role"] for m in rows], ["call", "call", "result", "result"])
        self.assertIn("Café", rows[2]["text"])
        self.assertNotIn("private lang", str(rows))
        self.assertEqual((await self.lookup(self.read, from_turn=3, to_turn=999))["matches"], [])

    async def test_bounded_utf8_results_and_short_snippets(self):
        self.history.turns[0].messages[0] = {"role": "user", "content": "🐈" * 4200 + "end"}
        result = await self.lookup(self.read, from_turn=0, to_turn=2)
        self.assertEqual(result["total_matches"], 4)
        self.assertTrue(result["truncated"])
        first, = result["matches"]
        self.assertTrue(first["truncated"])
        self.assertGreater(len(first["text"]), 4000)
        self.assertLessEqual(len(json.dumps(result["matches"], ensure_ascii=False).encode()), 16 * 1024)
        result = await self.lookup(self.search, queries=["END"], scope="user")
        self.assertEqual(result["matches"][0]["text"], "🐈" * 197 + "end")
        self.history.turns *= 50
        result = await self.lookup(self.search, queries=["END"], scope="user")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["total_matches"], 50)
        self.assertLessEqual(len(json.dumps(result["matches"], ensure_ascii=False).encode()), 16 * 1024)

    async def test_read_truncates_only_the_last_row_and_counts_json_escapes(self):
        text = 'line\n"🐈"\\\t' * 2000 + "last line"
        self.history.turns[0].messages[-1]["content"] = text
        result = await self.lookup(self.read, from_turn=0, to_turn=0)
        question, answer = result["matches"]
        self.assertEqual(question["text"], self.history.turns[0].user)
        self.assertNotIn("truncated", question)
        self.assertEqual(result["total_matches"], 2)
        self.assertTrue(result["truncated"] and answer["truncated"])
        self.assertTrue(text.startswith(answer["text"]))
        size = len(json.dumps(result["matches"], ensure_ascii=False).encode())
        self.assertLessEqual(size, 16 * 1024)
        self.assertGreater(size, 16 * 1024 - 4)
        result = await self.lookup(self.search, queries=["last line"])
        self.assertTrue(result["matches"][0]["text"].endswith("last line"))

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
                rows = body["matches"]
                self.assertEqual({m["position"] for m in rows}, {0})
                if messages[-1]["tool_call_id"] == "s":
                    match, = rows
                    self.assertEqual(body["history_calls_remaining"], 5)
                    self.assertEqual(match["role"], "result")
                    yield [call("r", "read_history", from_turn=0, to_turn=0, scope="all")]
                else:
                    self.assertEqual(body["history_calls_remaining"], 4)
                    self.assertEqual([m["role"] for m in rows], ["user", "assistant", "call", "call", "result", "result"])
                    self.assertIn("Café", rows[4]["text"])
                    self.assertNotIn("reasoning", str(rows))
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
