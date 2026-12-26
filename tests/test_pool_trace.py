"""Inspector capture at the LLM Pool boundary, with synthetic chat data."""

import asyncio
import json
from unittest.mock import patch

from app.conversation.controller import Conversation
from app.conversation.store import ChatLimit
from app.main import app
from app.tools.run_python import RunPython
from app.upstreams.llm.trace import MAX_EXCHANGE_BYTES, PoolTrace
from test_chat_tools import ChatFixture
from test_round_records import event
from test_tool_history import BASH, MODE, PYTHON, response


class TraceTests(ChatFixture):
    def send(self, path, *replies):
        self.replies.extend(replies)
        result = self.client.post(path + "/messages?dev", json={"text": "Question"})
        self.assertIn("no-store", result.headers["cache-control"])
        events = [json.loads(line) for line in result.text.splitlines()]
        return [e for e in events if e["type"] == "pool_trace"], events[-1]

    @patch(MODE, "full")
    def test_expanded_requests_match_pool_across_turns_and_parallel_calls(self):
        app.state.bash_enabled = True
        path = self.chat()
        extra = {**PYTHON, "private": "SECRET", "function": {**PYTHON["function"], "private": "SECRET"}}
        for history, calls in ((0, [extra]), (4, [extra, BASH])):
            traces, final = self.send(
                path, event("reasoning_text.delta", delta="streamed") +
                response(tool_calls=calls, reasoning_text="kept", metadata={"key": "SECRET"}),
                response("Done", output_text="Done", finish_reason="stop") +
                response("Duplicate", output_text="Duplicate"),
            )
            first, second = traces
            self.assertNotIn("SECRET", json.dumps(traces))
            self.assertNotIn("reuse", first)
            self.assertEqual(second["reuse"], history + 2)
            a, b = [t["exchange"] for t in traces]
            self.assertEqual(a["metadata"]["history_messages"], history)
            self.assertEqual(a["response"], {"reasoning_text": "kept", "tool_calls": [PYTHON, *calls[1:]]})
            self.assertEqual(b["response"], {"output_text": "Done", "finish_reason": "stop"})
            messages = b["request"]["messages"]
            self.assertEqual(messages[0]["reasoning_content"], "kept")
            self.assertEqual([m["tool_call_id"] for m in messages[1:]], [c["id"] for c in calls])
            messages[:0] = a["request"]["messages"]
            for exchange, actual in zip((a, b), self.requests[-2:]):
                self.assertEqual(exchange["request"], {k: v for k, v in actual.items()
                                                       if k not in ("fairness_key", "allow_remote")})
            saved = self.client.get(f"{path}/turns/{final['turn_id']}").json()
            self.assertNotIn("metadata", saved)
            self.assertNotIn("instructions", json.dumps(saved))
            self.assertNotIn("SECRET", json.dumps(saved))

    def test_prepared_request_matches_with_and_without_capture_after_system_merge(self):
        async def send(capture):
            self.replies.append(response("Done"))
            return [e async for e in Conversation().reply(
                app.state.llm_pool, "Question", trace_pool=capture, uploads=["é.pdf"],
                controls={"ordered_system_messages": False, "reasoning_effort": "low"},
            )]

        with patch("app.conversation.model.datetime") as clock:
            clock.now.return_value.astimezone.return_value.isoformat.return_value = "2026-01-01"
            ordinary, inspected = asyncio.run(send(False)), asyncio.run(send(True))
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertEqual(ordinary, [e for e in inspected if e["type"] != "pool_trace"])
        request = inspected[-2]["exchange"]["request"]
        self.assertEqual(request["instructions"].count("é.pdf"), 1)
        self.assertEqual(request["messages"], [{"role": "user", "content": "Question"}])
        self.assertEqual(request["reasoning_effort"], "low")

    def test_stop_during_delivery_preserves_calls(self):
        async def stop(capture):
            self.replies.append(response("Working", tool_calls=[PYTHON]))
            conversation = Conversation()
            stream = conversation.reply(app.state.llm_pool, "Question", trace_pool=capture,
                                        handlers=[RunPython(self.runner, owner="test")])
            async for item in stream:
                if item["type"] == ("pool_trace" if capture else "delta") and (capture or item["text"] == "\n\n"):
                    await stream.aclose()
                    break
            [turn] = conversation.turns
            self.assertEqual(turn.status, "interrupted")
            self.assertEqual(turn.messages[-1]["tool_calls"], [PYTHON])
            return turn.messages, turn.rounds

        self.assertEqual(asyncio.run(stop(False)), asyncio.run(stop(True)))
        self.runner.run.assert_not_awaited()

    def test_final_trace_follows_the_save_even_if_delivery_is_interrupted(self):
        async def stop():
            self.replies.append(response("Done", finish_reason="stop"))
            saved = []
            stream = Conversation(save_turn=saved.append).reply(app.state.llm_pool, "Question", trace_pool=True)
            async for item in stream:
                if item["type"] == "pool_trace":
                    await stream.aclose()
                    break
            [turn] = saved
            self.assertEqual((turn.status, turn.assistant), ("completed", "Done"))

        asyncio.run(stop())

    def test_empty_answer_includes_the_error_in_the_final_exchange(self):
        [record], terminal = self.send(self.chat(), response(finish_reason="stop"))
        self.assertEqual(record["exchange"]["metadata"]["error_code"], "model_error")
        self.assertEqual(terminal["type"], "error")

    def test_tool_schema_matches_the_definition_sent_to_the_model(self):
        schema = {"type": "array", "items": {"enum": ["day", "week"]}, "default": ["day"]}
        tools = [{"type": "function", "function": {"name": "report", "parameters": {
            "type": "object", "properties": {"periods": schema}, "required": ["periods"],
        }}}]
        trace = PoolTrace("none", 0)
        trace.start({"messages": [], "tools": tools, "decoding": {}})
        self.assertEqual(trace.event({"number": 1})["exchange"]["request"]["tools"], tools)

    def test_partial_prefix_and_bad_events_never_replay_transport_data(self):
        for end in ("", "event: response.completed\ndata: SECRET\n",
                    event("failed", error={"message": "SECRET", "code": "provider"})):
            [record], terminal = self.send(self.chat(), event("output_text.delta", delta="One", key="SECRET") +
                                           event("output_text.delta", delta=" two") +
                                           event("reasoning_text.delta", delta="why") + end)
            exchange = record["exchange"]
            self.assertEqual(exchange["metadata"]["state"], "partial")
            self.assertEqual(exchange["metadata"]["error_code"], "model_error")
            self.assertEqual(exchange["response"], {"output_text": "One two", "reasoning_text": "why"})
            self.assertNotIn("SECRET", json.dumps([record, terminal]))
            self.assertEqual(terminal["type"], "error")

    def test_failed_save_keeps_the_delivered_response_out_of_history(self):
        path = self.chat()
        with patch.object(self.store, "save_turn", side_effect=ChatLimit("Storage full.")):
            [record], terminal = self.send(path, response("Still visible."))
        self.assertEqual(record["exchange"]["response"]["output_text"], "Still visible.")
        self.assertTrue(terminal["unsaved"])
        self.assertNotIn("turn_id", terminal)
        self.assertEqual(self.client.get(path).json()["turns"], [])

    def test_invalid_call_does_not_expose_a_nested_object(self):
        call = {**PYTHON, "function": {"name": "run_python", "arguments": {"secret": "SECRET"}}}
        [record], terminal = self.send(self.chat(), response(tool_calls=[call]))
        self.assertEqual(record, {"type": "pool_trace", "round": 1})
        self.assertEqual(terminal["type"], "error")
        self.assertNotIn("SECRET", json.dumps(terminal))

    def test_changed_prefix_skipped_round_and_budget_reset_reuse(self):
        trace = PoolTrace("minimal", 0)

        def capture(n, text, **fields):
            trace.start({"model": "m", "decoding": {}, "messages": [{"role": "user", "content": text}],
                         "fairness_key": "SECRET", **fields})
            return trace.event({"number": n})

        first = capture(1, "é")
        self.assertNotIn("SECRET", json.dumps(first))
        self.assertNotIn("reuse", capture(2, "changed"))
        self.assertNotIn("reuse", capture(4, "changed"))
        self.assertEqual(capture(5, "changed", instructions="Different")["reuse"], 1)
        self.assertNotIn("exchange", capture(6, "changed", instructions="é" * (MAX_EXCHANGE_BYTES // 2)))
        self.assertNotIn("reuse", capture(7, "changed"))
        with patch("app.upstreams.llm.trace.MAX_EXCHANGE_BYTES", 100):
            [record], terminal = self.send(self.chat(), response("Answer intact"))
        self.assertEqual(record, {"type": "pool_trace", "round": 1})
        self.assertEqual(terminal["type"], "done")
