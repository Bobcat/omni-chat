import asyncio
from datetime import date, datetime, timedelta
import json
import unittest
from unittest.mock import patch

import httpx

from app.agent.history.render import model_history
from app.agent.prompts import reply as prompts
from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.agent.tools.web_search import MalformedSearchArguments, WebSearch, WebSearchError
from app.chats.turns import ChatTurn
from app.config import LIMITS
from app.upstreams.llm.client import LLMPool


def stream(*events):
    return httpx.Response(200, text="".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n" for name, payload in events
    ))


def search_call(call_id, query):
    return {
        "id": call_id, "type": "function", "function": {
            "name": "web_search", "arguments": json.dumps({"query": query, "language": "nl"}),
        },
    }


async def search_reply(conversation, pool, text, search, *, spoken=False):
    handlers = select_reply_tools(search, owner="guest")
    return [event async for event in conversation.reply(pool, text, spoken=spoken, handlers=handlers)]


class WebSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_round_sends_only_query_and_returns_clickable_sources(self):
        await self.check_search_round(spoken=False)

    async def test_spoken_search_round_keeps_source_links_out_of_spoken_text(self):
        await self.check_search_round(spoken=True)

    async def check_search_round(self, *, spoken):
        searches, replies = [], []
        history = [
            {"role": "user", "content": "Wat doet pathlib?"},
            {"role": "assistant", "content": "Het werkt met bestandspaden [1]."},
        ]
        latest = date.today().isoformat()
        cutoff = (date.today() - timedelta(days=14)).isoformat()
        tool_call = {
            "id": "call_1",
            "type": "function",
            "function": {
                "name": "web_search",
                "arguments": '{"query":"Python docs pathlib","language":"en","recent_days":14}',
            },
        }

        def deepseek(request):
            self.assertEqual(request.url.path, "/v1/tools/search")
            searches.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [
                {"title": "pathlib", "url": "https://docs.python.org/3/library/pathlib.html",
                 "summary": "Object-oriented filesystem paths", "date": latest + "T10:00:00Z"},
                {"title": "Stale page", "url": "https://example.com/old", "summary": "Skip",
                 "date": "2000-01-01T10:00:00Z"},
                {"title": "Undated page", "url": "https://example.com/undated",
                 "summary": "A result without publication metadata", "date": None},
                {"title": "Unknown date", "url": "https://example.com/unknown",
                 "summary": "A result with an unparseable date", "date": "unknown"},
                {"title": "Invalid URL", "url": "javascript:bad", "summary": "Skip", "date": latest},
            ]})

        def llm_pool(request):
            replies.append(json.loads(request.content))
            if len(replies) == 1:
                return stream(("response.completed", {"tool_calls": [tool_call]}))
            return stream(
                ("response.output_text.delta", {
                    "delta": "Zie de Python-documentatie." if spoken else "Zie de documentatie [1]."
                }),
                ("response.completed", {}),
            )

        fixed_clock = datetime.fromisoformat("2026-12-02T18:25:00+01:00")
        async with (
            httpx.AsyncClient(base_url="https://api.deepseek.com", transport=httpx.MockTransport(deepseek)) as search_client,
            httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm_client,
        ):
            conversation = Conversation([ChatTurn(history[:2], "gemma")])
            search = WebSearch(search_client)
            with patch("app.chats.turns.datetime") as clock:
                clock.now.return_value = fixed_clock
                events = await search_reply(conversation, LLMPool(llm_client, "gemma"), "Zoek dit op.", search, spoken=spoken)
            clock.now.assert_called_once_with()

        self.assertEqual(searches, [{
            "query": f"Python docs pathlib lang:en after:{cutoff}", "count": 5
        }])
        self.assertEqual([event["type"] for event in events],
                         ["model_round", "tool_call", "tool_call", "model_round", "delta", "done"])
        self.assertEqual(events[1], {
            "type": "tool_call",
            "id": "call_1",
            "name": "web_search",
            "round": 1,
            "status": "started",
            "arguments": json.loads(tool_call["function"]["arguments"]),
            "query": searches[0]["query"],
        })
        self.assertEqual(events[2]["id"], "call_1")
        self.assertEqual(events[2]["status"], "completed")
        self.assertEqual(events[2]["sources"], [
            {"number": 1, "title": "pathlib", "url": "https://docs.python.org/3/library/pathlib.html"},
            {"number": 2, "title": "Undated page", "url": "https://example.com/undated"},
            {"number": 3, "title": "Unknown date", "url": "https://example.com/unknown"},
        ])
        turn = conversation.turns[-1]
        [tool] = turn.tool_outcomes
        self.assertEqual(tool["query"], searches[0]["query"])
        self.assertTrue({"activity", "arguments", "sources", "wait_ms", "status"}.isdisjoint(tool))
        self.assertIn("run_ms", tool)
        self.assertNotIn("activity", turn.rounds[0])
        self.assertEqual(turn.tool_activity, [{**events[1], **events[2]}])
        self.assertEqual(conversation.next_source, 4)
        self.assertNotIn("Object-oriented filesystem paths", repr(turn.for_browser()))
        self.assertEqual(replies[0]["tools"][0]["function"]["name"], "web_search")
        instructions = prompts.ASSISTANT_INSTRUCTIONS + prompts.WEB_SEARCH_INSTRUCTIONS
        if spoken:
            instructions += prompts.VOICE_INSTRUCTIONS
            self.assertIn("Keep URLs and citation numbers out of the spoken text", instructions)
            self.assertEqual(events[4]["text"], "Zie de Python-documentatie.")
        for reply in replies:
            self.assertEqual(reply["instructions"], instructions)
            self.assertIn("In written answers, cite web_search results by number", instructions)
            self.assertIn("Use only numbers returned after the latest user message", instructions)
            self.assertIn("Use separate calls for separate questions", reply["tools"][0]["function"]["description"])
        self.assertTrue(all(reply["parallel_tool_calls"] for reply in replies))
        self.assertEqual(replies[1]["tools"], replies[0]["tools"])
        self.assertEqual(replies[1]["messages"][-2]["tool_calls"], [tool_call])
        tool_result = replies[1]["messages"][-1]
        self.assertEqual(tool_result["tool_call_id"], "call_1")
        results = json.loads(tool_result["content"])["results"]
        self.assertEqual([result["number"] for result in results], [1, 2, 3])
        self.assertEqual([result["published_at"] for result in results], [
            latest + "T10:00:00Z", None, None,
        ])
        clock_text = fixed_clock.astimezone().isoformat(timespec="seconds")
        for reply in replies:
            self.assertNotIn("Current server date and time", reply["instructions"])
            self.assertEqual(reply["messages"][:len(history)], history)
            self.assertEqual(reply["messages"][len(history)], {
                "role": "system",
                "content": f"Current server date and time at the start of this turn: {clock_text}.",
            })
            self.assertEqual(reply["messages"][len(history) + 1], {"role": "user", "content": "Zoek dit op."})
        self.assertEqual(model_history(conversation.turns, "none")[:len(history)], history)
        self.assertEqual(len(conversation.turns), 2)
        self.assertEqual(conversation.turns[-1].user, "Zoek dit op.")

    async def test_invalid_query_does_not_reach_deepseek(self):
        def unexpected_request(request):
            self.fail(f"Unexpected request to {request.url.path}")

        async with httpx.AsyncClient(
            base_url="https://api.deepseek.com",
            transport=httpx.MockTransport(unexpected_request),
        ) as client:
            with self.assertRaisesRegex(WebSearchError, "non-empty string for query"):
                await WebSearch(client).search(WebSearch.prepare('{"query":" ","language":"en"}'))

    def test_ambiguous_or_malformed_json_is_rejected(self):
        for arguments in ('{"query":"a","query":"b","language":"nl"}',
                          '[["query","a"],["language","nl"]]',
                          '{"query":"a","language":"nl","recent_days":NaN}',
                          "[" * 1500 + "]" * 1500):
            with self.subTest(arguments=arguments[:60]), self.assertRaises(MalformedSearchArguments):
                WebSearch.prepare(arguments)

    def test_invalid_search_fields_explain_the_allowed_values(self):
        for fields, hint in [
            ({"recent_days": 0}, f"1 to {LIMITS.search_days} for recent_days"),
            ({"recent_days": True}, "integer"),
            ({"extra": 1}, "only query, language"),
        ]:
            with self.subTest(fields=fields), self.assertRaisesRegex(WebSearchError, hint):
                WebSearch.prepare(json.dumps({"query": "weer", "language": "nl", **fields}))

    async def test_model_can_shorten_a_refused_query(self):
        searches = []

        def llm_pool(request):
            messages = json.loads(request.content)["messages"]
            if messages[-1]["role"] == "user":
                return stream(("response.completed", {"tool_calls": [search_call("long", "é" * 129)]}))
            result = json.loads(messages[-1]["content"])
            if messages[-1]["tool_call_id"] == "long":
                self.assertEqual(result, {"error": "The query has 129 characters. Use at most 96.",
                                          "search_calls_remaining": 3})
                return stream(("response.completed", {"tool_calls": [search_call("short", "weer")]}))
            self.assertEqual(result["search_calls_remaining"], 2)
            return stream(("response.output_text.delta", {"delta": "Geen resultaten."}), ("response.completed", {}))

        def search(request):
            searches.append(json.loads(request.content)["query"])
            return httpx.Response(200, json={"results": []})

        async with (
            httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm,
            httpx.AsyncClient(base_url="https://search.example", transport=httpx.MockTransport(search)) as client,
        ):
            events = await search_reply(Conversation(), LLMPool(llm, "gemma"), "Zoek dit op.", WebSearch(client))
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(searches, ["weer lang:nl"])

    async def test_incomplete_tool_call_stops_before_search_and_model_followup(self):
        requests = []

        def llm_pool(request):
            requests.append(json.loads(request.content))
            return stream(("response.completed", {"tool_calls": [search_call("valid", "wedstrijd"), {
                "id": "call_incomplete",
                "type": "function",
                "function": {
                    "name": "web_search",
                    "arguments": '{"language": "nl", "query": "weerverwachting',
                },
            }]}))

        def deepseek(request):
            self.fail(f"Unexpected request to {request.url.path}")

        async with (
            httpx.AsyncClient(
                base_url="https://api.deepseek.com", transport=httpx.MockTransport(deepseek),
            ) as search_client,
            httpx.AsyncClient(
                base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool),
            ) as llm_client,
        ):
            conversation = Conversation()
            pool = LLMPool(llm_client, "gemma")
            events = await search_reply(conversation, pool, "Zoek dit op.", WebSearch(search_client))

        self.assertEqual(len(requests), 1)
        self.assertEqual(events, [
            {"type": "model_round", "round": 1},
            {"type": "tool_call", "round": 1, "id": "valid", "name": "web_search", "status": "interrupted"},
            {
                "type": "tool_call", "id": "call_incomplete", "name": "web_search",
                "round": 1, "status": "failed", "error": "The model returned an invalid web search request.",
            },
            {"type": "error", "message": "The model returned an invalid web search request."},
        ])

    async def test_empty_and_failed_searches_still_complete_the_reply(self):
        first_reply = stream(("response.completed", {"tool_calls": [{
            "id": "call_no_results",
            "type": "function",
            "function": {
                "name": "web_search",
                "arguments": '{"query":"Python docs pathlib","language":"en"}',
            },
        }]}))
        final_reply = stream(
            ("response.output_text.delta", {"delta": "Ik kon het niet verifiëren."}),
            ("response.completed", {}),
        )
        for status, response, fields in [
            ("completed", httpx.Response(200, json={"results": []}), {"sources": []}),
            ("failed", httpx.Response(503), {"error": "The search service could not return results."}),
        ]:
            with self.subTest(status=status):
                replies = iter((first_reply, final_reply))
                async with (
                    httpx.AsyncClient(
                        base_url="https://api.deepseek.com", transport=httpx.MockTransport(lambda _: response),
                    ) as search_client,
                    httpx.AsyncClient(
                        base_url="http://llm-pool", transport=httpx.MockTransport(lambda _: next(replies)),
                    ) as llm_client,
                ):
                    conversation = Conversation()
                    pool = LLMPool(llm_client, "gemma")
                    events = await search_reply(conversation, pool, "Zoek dit op.", WebSearch(search_client))

                self.assertEqual(events[2], {
                    "type": "tool_call", "id": "call_no_results", "name": "web_search",
                    "round": 1, "status": status, **fields,
                })
                self.assertEqual([event["type"] for event in events[3:]], ["model_round", "delta", "done"])

    async def test_schema_invalid_tool_call_can_continue_without_search(self):
        requests = []
        call = {
            "id": "call_invalid_language",
            "type": "function",
            "function": {
                "name": "web_search",
                "arguments": '{"query":"weersverwachting","language":"nl-NL"}',
            },
        }

        def llm_pool(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return stream(("response.completed", {"tool_calls": [call]}))
            return stream(
                ("response.output_text.delta", {"delta": "Ik kon het niet verifiëren."}),
                ("response.completed", {}),
            )

        def deepseek(request):
            self.fail(f"Unexpected request to {request.url.path}")

        async with (
            httpx.AsyncClient(
                base_url="https://api.deepseek.com", transport=httpx.MockTransport(deepseek),
            ) as search_client,
            httpx.AsyncClient(
                base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool),
            ) as llm_client,
        ):
            conversation = Conversation()
            pool = LLMPool(llm_client, "gemma")
            events = await search_reply(conversation, pool, "Zoek dit op.", WebSearch(search_client))

        self.assertEqual(len(requests), 2)
        self.assertEqual(events[1]["status"], "failed")
        self.assertEqual([event["type"] for event in events], ["model_round", "tool_call", "model_round", "delta", "done"])
        self.assertEqual(requests[1]["messages"][-2]["tool_calls"], [call])
        tool_result = requests[1]["messages"][-1]
        self.assertEqual(tool_result["tool_call_id"], call["id"])
        self.assertIn('"nl,en"', events[1]["error"])
        self.assertEqual(json.loads(tool_result["content"]), {"error": events[1]["error"], "search_calls_remaining": 3})

    async def test_parallel_searches_and_later_round_keep_model_order(self):
        requests = []
        completed = []
        second_finished = asyncio.Event()
        now = 0
        first_round = [search_call("weather", "weer"), search_call("fixture", "wedstrijd")]
        later_round = [search_call("venue", "stadion")]

        def llm_pool(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return stream(
                    ("response.output_text.delta", {"delta": "Ik kijk het na."}),
                    ("response.completed", {"tool_calls": first_round}),
                )
            if len(requests) == 2:
                return stream(("response.completed", {"tool_calls": later_round}))
            return stream(
                ("response.output_text.delta", {"delta": "Het regent [1]. De wedstrijd is thuis [2][3]."}),
                ("response.completed", {}),
            )

        async def deepseek(request):
            query = json.loads(request.content)["query"].split()[0]
            nonlocal now
            if query == "weer":
                await asyncio.wait_for(second_finished.wait(), timeout=1)
                now = 3
            elif query == "wedstrijd":
                now = 1
                second_finished.set()
            completed.append(query)
            return httpx.Response(200, json={"results": [
                {"title": query, "url": f"https://example.com/{query}", "summary": query},
            ]})

        async with (
            httpx.AsyncClient(base_url="http://search", transport=httpx.MockTransport(deepseek)) as search_client,
            httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm_client,
        ):
            conversation = Conversation()
            pool = LLMPool(llm_client, "gemma")
            with patch("app.agent.tools.contract.monotonic", lambda: now):
                events = await search_reply(conversation, pool, "Zoek beide op.", WebSearch(search_client))

        first, second, _ = conversation.turns[-1].tool_outcomes
        self.assertEqual([first["run_ms"], second["run_ms"]], [3000, 1000])
        self.assertEqual(completed, ["wedstrijd", "weer", "stadion"])
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual([(event["id"], event["status"]) for event in events if event["type"] == "tool_call"], [
            ("weather", "started"), ("fixture", "started"),
            ("weather", "completed"), ("fixture", "completed"),
            ("venue", "started"), ("venue", "completed"),
        ])
        history = requests[2]["messages"]
        self.assertEqual([message["content"] for message in history if message["role"] == "assistant"], [
            "Ik kijk het na.", "",
        ])
        self.assertEqual([message["tool_call_id"] for message in history if message["role"] == "tool"], [
            "weather", "fixture", "venue",
        ])
        self.assertEqual([
            (result["number"], result["title"])
            for message in history if message["role"] == "tool"
            for result in json.loads(message["content"])["results"]
        ], [(1, "weer"), (2, "wedstrijd"), (3, "stadion")])
        self.assertEqual(conversation.turns[-1].assistant, (
            "Ik kijk het na.\n\nHet regent [1]. De wedstrijd is thuis [2][3]."
        ))

    async def test_search_timeout_preserves_other_results_and_budget_ends_search(self):
        requests, searches = [], []
        calls = [search_call(query, query) for query in ("slow", "fast", "excess")]

        def llm_pool(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return stream(("response.completed", {"tool_calls": calls}))
            return stream(
                ("response.output_text.delta", {"delta": "Ik kon één resultaat verifiëren."}),
                ("response.completed", {}),
            )

        async def deepseek(request):
            query = json.loads(request.content)["query"].split()[0]
            searches.append(query)
            if query == "slow":
                await asyncio.Event().wait()
            return httpx.Response(200, json={"results": [
                {"title": "Fast", "url": "https://example.com/fast", "summary": "Fast"},
            ]})

        async with (
            httpx.AsyncClient(base_url="http://search", transport=httpx.MockTransport(deepseek)) as search_client,
            httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm_client,
        ):
            pool = LLMPool(llm_client, "gemma")
            conversation = Conversation()
            limits = LIMITS.model_copy(update={"search_calls_per_reply": 2, "search_timeout_s": 0.02})
            with patch("app.agent.tools.web_search.LIMITS", limits):
                events = await search_reply(conversation, pool, "Zoek dit op.", WebSearch(search_client))

        self.assertCountEqual(searches, ["slow", "fast"])
        self.assertEqual(events[-1], {"type": "done"})
        self.assertEqual(requests[1]["tools"], requests[0]["tools"])
        self.assertEqual(requests[1]["tool_choice"], "none")
        self.assertEqual(requests[1]["instructions"], requests[0]["instructions"])
        results = {
            message["tool_call_id"]: json.loads(message["content"])
            for message in requests[1]["messages"] if message["role"] == "tool"
        }
        self.assertEqual(list(results), ["slow", "fast", "excess"])
        self.assertTrue(all(r["search_calls_remaining"] == 0 and r["search_status"] for r in results.values()))
        self.assertEqual(results["slow"]["error"], "The search timed out.")
        self.assertEqual(results["fast"]["results"][0]["number"], 1)
        self.assertEqual(results["excess"]["error"], "The search budget for this reply was reached.")
        self.assertEqual(results["excess"]["tool_status"], prompts.TOOLS_CLOSED)

    async def test_raw_tool_frames_after_search_are_not_streamed_or_saved(self):
        frames = [
            "<tool_ca", "ll>\n<func", "tion=web_search>\n<parameter=query>extra</parameter>",
            "</function></tool_ca", "ll><tool_call>\n<function=web_search>",
            "</function></tool_call>",
        ]
        for answer in ("De goedkoopste geverifieerde optie is € 17.899 [1].", ""):
            with self.subTest(answer=answer):
                requests, searches = [], []

                def llm_pool(request):
                    requests.append(json.loads(request.content))
                    if len(requests) == 1:
                        calls = [search_call(str(i), f"winkel {i}") for i in range(4)]
                        return stream(("response.completed", {"tool_calls": calls}))
                    self.assertEqual(requests[-1]["tool_choice"], "none")
                    if len(requests) == 3:
                        self.assertIn(prompts.FINAL_RETRY, requests[-1]["messages"][-1]["content"])
                    return stream(
                        *(("response.output_text.delta", {"delta": piece}) for piece in [*frames, answer]),
                        ("response.completed", {}),
                    )

                def deepseek(request):
                    searches.append(json.loads(request.content)["query"])
                    return httpx.Response(200, json={"results": [
                        {"title": "Webshop", "url": "https://example.com/gpu", "summary": "€ 17.899"},
                    ]})

                async with (
                    httpx.AsyncClient(base_url="http://search", transport=httpx.MockTransport(deepseek)) as search_client,
                    httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm_client,
                ):
                    pool = LLMPool(llm_client, "qwen")
                    chat = Conversation()
                    events = await search_reply(chat, pool, "Vergelijk de winkels.", WebSearch(search_client))

                self.assertEqual(len(searches), 4)
                self.assertEqual(len(requests), 2 if answer else 3)
                self.assertEqual("".join(e["text"] for e in events if e["type"] == "delta"), answer)
                if answer:
                    self.assertEqual(events[-1], {"type": "done"})
                    self.assertEqual(chat.turns[-1].assistant, answer)
                else:
                    self.assertEqual(events[-1]["type"], "error")
                    self.assertEqual(chat.turns[-1].status, "interrupted")
                    self.assertEqual(chat.turns[-1].assistant, "")
                    history = model_history(chat.turns, "full")
                    self.assertEqual(history[-1]["content"], "[Reply interrupted]")
                    self.assertEqual(sum(m["role"] == "tool" for m in history), 4)

    async def test_duplicate_tool_ids_reject_batch_before_search(self):
        def llm_pool(request):
            return stream(("response.completed", {"tool_calls": [
                search_call("duplicate", "weer"), search_call("duplicate", "wedstrijd"),
            ]}))

        def deepseek(request):
            self.fail(f"Unexpected request to {request.url.path}")

        async with (
            httpx.AsyncClient(base_url="http://search", transport=httpx.MockTransport(deepseek)) as search_client,
            httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm_client,
        ):
            conversation = Conversation()
            pool = LLMPool(llm_client, "gemma")
            events = await search_reply(conversation, pool, "Zoek beide op.", WebSearch(search_client))

        interrupted = {"type": "tool_call", "round": 1, "id": "duplicate", "name": "web_search", "status": "interrupted"}
        self.assertEqual(events, [
            {"type": "model_round", "round": 1}, interrupted, interrupted,
            {"type": "error", "message": "llm-pool repeated a tool call ID."},
        ])
        self.assertEqual(conversation.turns[-1].status, "failed")
        self.assertEqual(model_history(conversation.turns, "full"), [])

    async def test_direct_answer_with_and_without_search(self):
        for search in (None, WebSearch(None)):
            with self.subTest(search_enabled=search is not None):
                requests = []

                async def llm_pool(request):
                    requests.append(json.loads(request.content))
                    return stream(
                        ("response.output_text.delta", {"delta": "Hallo."}),
                        ("response.completed", {}),
                    )

                async with httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm_client:
                    conversation = Conversation()
                    events = await search_reply(conversation, LLMPool(llm_client, "gemma"), "Hoi.", search)

                self.assertEqual(len(requests), 1)
                self.assertEqual("tools" in requests[0], search is not None)
                self.assertEqual(events, [
                    {"type": "model_round", "round": 1}, {"type": "delta", "text": "Hallo."}, {"type": "done"},
                ])

    async def test_slow_model_can_search_again_after_a_minute(self):
        requests = []
        loop = asyncio.get_running_loop()
        clock, elapsed = loop.time, 0

        async def llm_pool(request):
            nonlocal elapsed
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return stream(("response.completed", {"tool_calls": [search_call("weather", "weer")]}))
            if len(requests) == 2:
                elapsed += 61
                return stream(("response.completed", {"tool_calls": [search_call("rain", "regen")]}))
            return stream(
                ("response.output_text.delta", {"delta": "Regen [2]."}),
                ("response.completed", {}),
            )

        def deepseek(request):
            return httpx.Response(200, json={"results": [
                {"title": "Weer", "url": "https://example.com/weather", "summary": "Regen"},
            ]})

        async with (
            httpx.AsyncClient(base_url="http://search", transport=httpx.MockTransport(deepseek)) as search_client,
            httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm_client,
        ):
            conversation = Conversation()
            pool = LLMPool(llm_client, "gemma")
            with patch.object(loop, "time", lambda: clock() + elapsed):
                events = await search_reply(conversation, pool, "Zoek dit op.", WebSearch(search_client))

        self.assertEqual(events[-1], {"type": "done"})
        self.assertTrue(all(r["tools"] == requests[0]["tools"] for r in requests))
        self.assertEqual([r.get("tool_choice") for r in requests], [None, None, None])
        self.assertEqual(requests[-1]["messages"][-1]["tool_call_id"], "rain")
        self.assertEqual(json.loads(requests[-1]["messages"][-1]["content"])["results"][0]["number"], 2)
