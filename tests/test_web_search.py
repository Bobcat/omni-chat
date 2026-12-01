from datetime import date, timedelta
import json
import unittest

import httpx

from app.conversation.controller import Conversation
from app.tools.web_search import WebSearch, WebSearchError
from app.upstreams.llm_pool import LLMPool


def stream(*events):
    return httpx.Response(200, text="".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n" for name, payload in events
    ))


class WebSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_round_sends_only_query_and_returns_clickable_sources(self):
        await self.check_search_round(spoken=False)

    async def test_spoken_search_round_keeps_source_links_out_of_spoken_text(self):
        await self.check_search_round(spoken=True)

    async def check_search_round(self, *, spoken):
        searches, replies = [], []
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

        async with (
            httpx.AsyncClient(base_url="https://api.deepseek.com", transport=httpx.MockTransport(deepseek)) as search_client,
            httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as llm_client,
        ):
            conversation = Conversation(web_search=WebSearch(search_client, market="the Netherlands"))
            events = [
                event async for event in conversation.reply(
                    LLMPool(llm_client, "gemma"), "Zoek dit op.", spoken=spoken
                )
            ]

        self.assertEqual(searches, [{
            "query": f"Python docs pathlib lang:en after:{cutoff}", "count": 5
        }])
        self.assertEqual([event["type"] for event in events], ["tool_call", "tool_call", "delta", "done"])
        self.assertEqual(events[0], {
            "type": "tool_call",
            "id": "call_1",
            "name": "web_search",
            "status": "started",
            "arguments": json.loads(tool_call["function"]["arguments"]),
            "query": searches[0]["query"],
        })
        self.assertEqual(events[1]["id"], "call_1")
        self.assertEqual(events[1]["status"], "completed")
        self.assertEqual(events[1]["sources"], [
            {"title": "pathlib", "url": "https://docs.python.org/3/library/pathlib.html"},
            {"title": "Undated page", "url": "https://example.com/undated"},
            {"title": "Unknown date", "url": "https://example.com/unknown"},
        ])
        self.assertEqual(replies[0]["tools"][0]["function"]["name"], "web_search")
        if spoken:
            self.assertIn("Keep URLs and citation numbers out of the spoken text", replies[1]["instructions"])
            self.assertNotIn("supplied numbers", replies[1]["instructions"])
            self.assertEqual(events[2]["text"], "Zie de Python-documentatie.")
        self.assertNotIn("tools", replies[1])
        self.assertEqual(replies[1]["messages"][-2]["tool_calls"], [tool_call])
        tool_result = replies[1]["messages"][-1]
        self.assertEqual(tool_result["tool_call_id"], "call_1")
        results = json.loads(tool_result["content"])["results"]
        self.assertEqual([result["number"] for result in results], [1, 2, 3])
        self.assertEqual([result["published_at"] for result in results], [
            latest + "T10:00:00Z", None, None,
        ])
        self.assertRegex(replies[0]["instructions"], r"Current server date and time .*: \d{4}-\d{2}-\d{2}T")
        self.assertIn("The default shopping market is the Netherlands.", replies[0]["instructions"])
        self.assertEqual([message["role"] for message in conversation.messages], ["user", "assistant"])

    async def test_invalid_query_does_not_reach_deepseek(self):
        def unexpected_request(request):
            self.fail(f"Unexpected request to {request.url.path}")

        async with httpx.AsyncClient(
            base_url="https://api.deepseek.com",
            transport=httpx.MockTransport(unexpected_request),
        ) as client:
            with self.assertRaisesRegex(WebSearchError, "invalid"):
                await WebSearch(client).search(WebSearch.prepare('{"query":" ","language":"en"}'))

    async def test_incomplete_tool_call_stops_before_search_and_model_followup(self):
        requests = []

        def llm_pool(request):
            requests.append(json.loads(request.content))
            return stream(("response.completed", {"tool_calls": [{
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
            conversation = Conversation(web_search=WebSearch(search_client))
            pool = LLMPool(llm_client, "gemma")
            events = [event async for event in conversation.reply(pool, "Zoek dit op.")]

        self.assertEqual(len(requests), 1)
        self.assertEqual(events, [
            {
                "type": "tool_call", "id": "call_incomplete", "name": "web_search",
                "status": "failed", "error": "The model returned an invalid web search request.",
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
                    conversation = Conversation(web_search=WebSearch(search_client))
                    pool = LLMPool(llm_client, "gemma")
                    events = [event async for event in conversation.reply(pool, "Zoek dit op.")]

                self.assertEqual(events[1], {
                    "type": "tool_call", "id": "call_no_results", "name": "web_search",
                    "status": status, **fields,
                })
                self.assertEqual([event["type"] for event in events[2:]], ["delta", "done"])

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
            conversation = Conversation(web_search=WebSearch(search_client))
            pool = LLMPool(llm_client, "gemma")
            events = [event async for event in conversation.reply(pool, "Zoek dit op.")]

        self.assertEqual(len(requests), 2)
        self.assertEqual(events[0]["status"], "failed")
        self.assertEqual([event["type"] for event in events], ["tool_call", "delta", "done"])
        self.assertEqual(requests[1]["messages"][-2]["tool_calls"], [call])
        tool_result = requests[1]["messages"][-1]
        self.assertEqual(tool_result["tool_call_id"], call["id"])
        self.assertEqual(json.loads(tool_result["content"]), {"error": events[0]["error"]})
