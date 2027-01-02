import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from app.agent.history.tokens import encoded, message_tokens, prose_tokens, result_budget
from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.agent.tools.contract import ToolError
from app.agent.tools.history import History, _matches
from app.chats.store import ChatStore
from app.chats.turns import ChatTurn
from app.config import ChatSettings
from app.upstreams.llm.client import ContextLimitExceeded
from test_chat_json import records
from test_tool_history import call


class ReadHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.history = History(tuple(records()), lambda: True)
        self.search, self.read = self.history.tools()
        for tool in (self.search, self.read):
            tool.limit_output(result_budget(None), prose_tokens)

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
        self.assertEqual(result["next_cursor"], f"0-2-conversation-{len(first['text'])}")
        self.assertLessEqual(prose_tokens(json.dumps(result["matches"], ensure_ascii=False)), 4096)
        result = await self.lookup(self.search, queries=["END"], scope="user")
        self.assertEqual(result["matches"][0]["text"], "🐈" * 197 + "end")
        self.history.turns *= 50
        result = await self.lookup(self.search, queries=["END"], scope="user")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["total_matches"], 50)
        self.assertNotIn("next_cursor", result)
        self.assertLessEqual(prose_tokens(json.dumps(result["matches"], ensure_ascii=False)), 4096)
        self.assertNotIn("cursor", self.search.definition["function"]["parameters"]["properties"])

    async def test_plain_text_continues_past_the_four_bytes_per_token_bound(self):
        text = "plain words " * 1800
        self.history.turns[0].messages[0]["content"] = text
        args = dict(from_turn=0, to_turn=0, scope="user")
        first = await self.lookup(self.read, **args)
        self.assertTrue(first["truncated"])
        start = first["matches"][0]["text"]
        self.assertEqual(first["next_cursor"], f"0-0-user-{len(start)}")
        second = await self.lookup(self.read, cursor=first["next_cursor"])
        self.assertEqual(start + second["matches"][0]["text"], text)
        self.assertFalse(second["truncated"])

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
        self.assertLessEqual(prose_tokens(json.dumps(result["matches"], ensure_ascii=False)), 4096)
        self.assertEqual(result["next_cursor"], f"0-0-conversation-{len(question['text']) + len(answer['text'])}")
        answer["text"] += text[len(answer["text"])]
        self.assertGreater(prose_tokens(json.dumps(result["matches"], ensure_ascii=False)), 4096)
        result = await self.lookup(self.search, queries=["last line"])
        self.assertTrue(result["matches"][0]["text"].endswith("last line"))

    async def test_pages_reassemble_original_entries_including_repeated_roles(self):
        self.history.turns[0].messages[2]["content"] = json.dumps({"stdout": '€\n"🐈"\\\t' * 1700}, ensure_ascii=False)
        args = dict(from_turn=0, to_turn=2, scope="all")
        original = list(_matches(self.history.turns, **args))
        rebuilt = []
        while True:
            page = await self.lookup(self.read, **args)
            self.assertEqual(page["total_matches"], len(original))
            self.assertLessEqual(prose_tokens(json.dumps(page["matches"], ensure_ascii=False)), 4096)
            for row in page["matches"]:
                if rebuilt and rebuilt[-1].pop("truncated", False):
                    row["text"] = rebuilt.pop()["text"] + row["text"]
                rebuilt.append(row)
            if not page["truncated"]:
                self.assertNotIn("next_cursor", page)
                break
            # Glimmer copied the continuation but changed both the range and the scope.
            args = dict(cursor=page["next_cursor"], from_turn=0, to_turn=0, scope="tools")
        self.assertIn("cursor", args)
        self.assertEqual(rebuilt, original)

    async def test_cursor_ends_at_last_available_turn_even_after_new_messages(self):
        first, last = _matches(self.history.turns, from_turn=2)
        self.read.limit_output(prose_tokens(json.dumps([first], ensure_ascii=False)), prose_tokens)
        page = await self.lookup(self.read, from_turn=2, to_turn=999)
        self.history.turns += (self.history.turns[0],)
        self.read.limit_output(4096, prose_tokens)
        second = await self.lookup(self.read, cursor=page["next_cursor"])
        self.assertEqual(second, {"matches": [last], "total_matches": 2, "truncated": False})

    async def test_exact_row_boundary_and_cursors_at_or_beyond_end(self):
        args = dict(from_turn=2, to_turn=2)
        first, last = _matches(self.history.turns, **args)
        length = len(first["text"]) + len(last["text"])
        self.read.limit_output(prose_tokens(json.dumps([first], ensure_ascii=False)), prose_tokens)
        page = await self.lookup(self.read, **args)
        self.assertEqual(page["matches"], [first])
        self.assertEqual(page["next_cursor"], f"2-2-conversation-{len(first['text'])}")
        page = await self.lookup(self.read, cursor=page["next_cursor"])
        self.assertEqual(page, {"matches": [last], "total_matches": 2, "truncated": False})
        for offset in (length, length + 1):
            with self.assertRaisesRegex(ToolError, f"{length} characters"):
                await self.lookup(self.read, cursor=f"2-2-conversation-{offset}")
        with self.assertRaisesRegex(ToolError, "0 characters"):
            await self.lookup(self.read, cursor="1-1-all-1")

    async def test_tiny_page_cannot_make_progress(self):
        for tool in (self.search, self.read):
            tool.limit_output(1, prose_tokens)
        with self.assertRaisesRegex(ToolError, "cannot fit"):
            await self.lookup(self.search, queries=["één"])
        with self.assertRaisesRegex(ToolError, "cannot fit"):
            await self.lookup(self.read, from_turn=0, to_turn=0)

    async def test_snippets_keep_long_literals_after_expanding_case_folds(self):
        needle = "A" * 200
        self.history.turns[0].messages[0] = {"role": "user", "content": "ß" * 300 + needle + "z" * 300}
        result = await self.lookup(self.search, queries=[needle.lower()])
        self.assertEqual(result["matches"][0]["text"], needle)

    def test_invalid_calls_are_recoverable_and_share_the_budget(self):
        for index, invalid in enumerate((
            ('[]', '{"queries":[]}', '{"queries":[1]}', '{"queries":[" "]}', '{"queries":["x"],"scope":"debug"}',
             '{"queries":["one"],"queries":["two"]}', json.dumps({"queries": ["a"] * 9}),
             json.dumps({"queries": ["z" * 201]}), '{"queries":["a"],"cursor":"0-1-all-2"}'),
            ('{}', '{"from_turn":true,"to_turn":1}', '{"from_turn":-1,"to_turn":0}', '{"from_turn":2,"to_turn":1}',
             '{"from_turn":0,"to_turn":1,"offset":1}', '{"cursor":"0-2-all-1","chat_id":1}',
             *(json.dumps(dict(cursor=v)) for v in [True, 1, None, [], {}, "", "1", "2-1-all-5", "0-1-debug-5",
                                                    "0-1-all--5", "0-1-all-0", "0-1-all-1x", "0-1-all-" + "7"*5000]),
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

    async def test_deletion_and_expiry_between_pages(self):
        store = ChatStore(Path(self.enterContext(TemporaryDirectory())) / "chat.db")
        self.read.limit_output(65, prose_tokens)
        for delete in (True, False):
            chat_id = str(uuid4())
            owner, _ = store.create_chat(None, chat_id, "local")
            self.history.owned = lambda: store.owns_chat(owner, chat_id)
            first = await self.lookup(self.read, from_turn=0, to_turn=2)
            if delete:
                self.assertTrue(store.delete_chat(owner, chat_id))
            else:
                with store._connect() as db:
                    db.execute("UPDATE guests SET expires_at = 0 WHERE id = ?", (owner,))
            with self.assertRaisesRegex(ToolError, "no longer available"):
                await self.lookup(self.read, cursor=first["next_cursor"])

    async def test_loss_of_ownership_during_lookup_hides_text_and_length(self):
        self.read.limit_output(65, prose_tokens)
        first = await self.lookup(self.read, from_turn=0, to_turn=2)
        for cursor in (first["next_cursor"], "0-2-conversation-1000000000"):
            self.history.owned = Mock(side_effect=[True, False])
            with self.assertRaisesRegex(ToolError, "no longer available"):
                await self.lookup(self.read, cursor=cursor)

    @patch("app.agent.tool_loop.HISTORY_TOOLS", True)
    @patch("app.agent.tool_loop.select_history", return_value=None)
    async def test_six_full_pages_leave_room_for_an_answer(self, select):
        controls = dict(context_limit_tokens=32768, max_output_tokens=8192, thinking="enabled")
        settings = ChatSettings(tool_history_mode="auto", transcript_access=True)
        for parallel in (False, True):
            turns = [ChatTurn([{"role": "user", "content": "Question"},
                               {"role": "assistant", "content": "7" * size}], "local")
                     for size in (15000, 7000, 7000)]
            chat = Conversation(turns, model="local", temporary=parallel)
            history = History(tuple(turns), lambda: True)

            async def stream(messages, *, instructions, tools, **kwargs):
                cost = message_tokens(messages) + encoded(tools) + prose_tokens(instructions)
                if cost + 8192 > 32768:
                    raise ContextLimitExceeded("test window full")
                pages = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
                if len(pages) == 6:
                    for page in pages:
                        self.assertEqual(prose_tokens(json.dumps(page["matches"], ensure_ascii=False)), 2048)
                    self.assertEqual(pages[-1]["history_calls_remaining"], 0)
                    yield "Done"
                    return
                first = call("0", "read_history", from_turn=0, to_turn=0, scope="assistant")
                if parallel:
                    yield [first, *(call(str(i), "read_history", cursor=f"0-0-assistant-{i * 2000}") for i in range(1, 6))]
                elif pages:
                    yield [call(str(len(pages)), "read_history", cursor=pages[-1]["next_cursor"])]
                else:
                    yield [first]

            async for event in chat.reply(Mock(stream_reply=stream), "Read", handlers=history.tools(),
                                          settings=settings, controls=controls, spoken=parallel):
                pass
            self.assertEqual(event["type"], "done")
            self.assertEqual(chat.turns[-1].assistant, "Done")
            self.assertEqual(history.remaining, 0)
            self.assertTrue(any(r["status"] == "context_limit_exceeded" for r in chat.turns[-1].rounds))

    @patch("app.agent.tool_loop.HISTORY_TOOLS", True)
    async def test_stop_during_continuation_keeps_only_the_first_page(self):
        first = self.history.turns[0]
        first.messages[3]["content"] = "1" * 8000
        chat = Conversation([first], model="local")
        settings = ChatSettings(tool_history_mode="none", transcript_access=True)

        async def stream(messages, **kwargs):
            if messages[-1]["role"] == "tool":
                yield [call("next", "read_history", cursor=json.loads(messages[-1]["content"])["next_cursor"])]
            else:
                yield [call("first", "read_history", from_turn=0, to_turn=0, scope="tools")]

        async def reply():
            async for event in chat.reply(Mock(stream_reply=stream), "Read", handlers=self.history.tools(),
                                          settings=settings):
                pass

        started = asyncio.Event()
        original = asyncio.to_thread

        async def pause(fn, *args, **kwargs):
            if fn.__name__ == "_lookup" and args[-1]:
                started.set()
                await asyncio.Future()
            return await original(fn, *args, **kwargs)

        with patch("asyncio.to_thread", pause):
            task = asyncio.create_task(reply())
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(chat.turns[-1].status, "interrupted")
        pages = [m for m in chat.turns[-1].messages if m["role"] == "tool"]
        self.assertEqual(len(pages), 1)
        self.assertIn("next_cursor", pages[0]["content"])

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
