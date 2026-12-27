"""Inspector capture at the LLM Pool boundary, with synthetic chat data."""

import asyncio
import json
from unittest.mock import patch

from app import prompts
from app.conversation.controller import Conversation
from app.conversation.store import ChatLimit
from app.main import app
from app.tools.run_python import RunPython
from app.upstreams.llm.trace import MAX_EXCHANGE_BYTES, PoolTrace
from test_chat_tools import ChatFixture, PUBLIC
from test_round_records import event
from test_tool_history import BASH, MODE, PYTHON, response


class TraceTests(ChatFixture):
    def send(self, path, *replies):
        self.replies.extend(replies)
        result = self.client.post(path + "/messages?dev", json={"text": "Question"})
        self.assertIn("no-store", result.headers["cache-control"])
        events = [json.loads(line) for line in result.text.splitlines()]
        return [e for e in events if e["type"] == "pool_trace"], events[-1]

    def test_transcript_restrictions_match_the_saved_record_and_skip_encoding(self):
        path = self.chat()
        public = {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}
        for enabled, allow, public_files, runner, expected in (
            (False, True, True, self.runner, "off"),
            (False, False, False, self.runner, "off"),
            (True, False, False, self.runner, "server"),
            (True, True, True, None, "server"),
            (True, True, False, self.runner, "profile"),
        ):
            with (self.subTest(state=expected, server=allow, profile=public_files),
                  patch.dict(app.state._state, {"public_files": public_files, "sandbox_pool": runner}),
                  patch("app.conversation.controller.SANDBOX_CHAT_JSON", allow),
                  patch("app.conversation.controller.ChatJSON", side_effect=AssertionError("encoded"))):
                self.client.headers.update(public)
                self.set_settings(path, "none", enabled)
                [trace], final = self.send(path, response("Done"))
                metadata = trace["exchange"]["metadata"]
                saved = self.client.get(f"{path}/turns/{final['turn_id']}").json()
                self.assertIs(saved["transcript_access"], enabled)
                self.assertIs(metadata["transcript_access"], enabled)
                self.assertEqual(saved["rounds"][0]["transcript"], {"state": expected})
                self.assertEqual(metadata["transcript"], saved["rounds"][0]["transcript"])
                self.assertNotIn("/chat.json", self.requests[-1]["instructions"])
                self.assertNotIn("transcript", self.requests[-1])
                if public_files and runner:
                    self.assertIn(prompts.CHAT_FILE_INSTRUCTIONS, self.requests[-1]["instructions"])
                    self.assertEqual(self.requests[-1]["tools"][0]["function"]["name"], "run_python")

    @patch("app.conversation.controller.SANDBOX_CHAT_JSON", True)
    def test_snapshot_metadata_follows_actual_round_even_when_tools_close(self):
        path = self.chat()
        self.set_settings(path, "none")
        self.send(path, response(tool_calls=[PYTHON]), response("Done"))

        def finish(*args, **kwargs):
            self.runner.available = False
            return self.runner.run.return_value

        self.runner.run.side_effect = finish
        traces, final = self.send(path, response(tool_calls=[PYTHON]), response("Done"))
        raw = self.runner.run.await_args.kwargs["chat_json"]
        expected = [{"state": "available", "bytes": len(raw)}, {"state": "no_eligible_tools"}]
        saved = self.client.get(f"{path}/turns/{final['turn_id']}").json()
        self.assertEqual([step["transcript"] for step in saved["rounds"]], expected)
        self.assertEqual([t["exchange"]["metadata"]["transcript"] for t in traces], expected)
        first, second = [t["exchange"]["request"] for t in traces]
        self.assertIn(prompts.CHAT_JSON_INSTRUCTIONS, first["instructions"])
        self.assertEqual(first["tools"], second["tools"])
        self.assertEqual(first["instructions"], second["instructions"])
        self.assertEqual(second["tool_choice"], "none")
        self.assertNotIn("transcript_access", json.dumps(self.requests))

    @patch("app.conversation.controller.SANDBOX_CHAT_JSON", True)
    def test_available_without_a_tool_call_and_too_large_are_distinct(self):
        path = self.chat()
        self.set_settings(path, "none")
        first, _ = self.send(path, response(tool_calls=[PYTHON]), response("Done"))
        self.assertEqual(first[0]["exchange"]["metadata"]["transcript"], {"state": "nothing_omitted"})
        self.runner.run.reset_mock()
        for limit, state in ((8 << 20, "available"), (1, "too_large")):
            with patch("app.conversation.controller.MAX_CHAT_BYTES", limit):
                [trace], final = self.send(path, response("Done"))
                status = trace["exchange"]["metadata"]["transcript"]
                self.assertEqual(status["state"], state)
                saved = self.client.get(f"{path}/turns/{final['turn_id']}").json()
                self.assertEqual(saved["rounds"][0]["transcript"], status)
                self.assertEqual("bytes" in status, state == "available")
                self.assertEqual("/chat.json" in self.requests[-1]["instructions"], state == "available")
        self.runner.run.assert_not_awaited()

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
                                                       if k not in ("fairness_key", "allow_remote", "return_prompt_text")})
            saved = self.client.get(f"{path}/turns/{final['turn_id']}").json()
            self.assertNotIn("metadata", saved)
            self.assertNotIn("instructions", json.dumps(saved))
            self.assertNotIn("SECRET", json.dumps(saved))

    def test_prompt_is_local_live_only_on_both_sites(self):
        path = self.chat()
        marker = "één ☃ <|system|> \n"
        metadata = {"prompt_text": marker, "other": "SECRET"}
        self.replies.append(response("Ordinary", metadata=metadata))
        normal = self.client.post(path + "/messages", json={"text": "Question"})
        self.assertNotIn("return_prompt_text", self.requests[-1])
        self.assertNotIn("prompt_text", normal.text)
        for headers in ({}, {"Host": "chat.example.test", "X-Forwarded-Proto": "https", "Origin": PUBLIC}):
            with patch.dict(app.state._state, {"public_files": True}):
                self.client.headers.update(headers)
                traces, final = self.send(path, response(tool_calls=[PYTHON], metadata=metadata),
                                          response("Answer", metadata={"prompt_text": marker + "result"}))
            self.assertTrue(all(r["return_prompt_text"] for r in self.requests[-2:]))
            self.assertEqual([t["exchange"]["prompt_text"] for t in traces], [marker, marker + "result"])
            self.assertNotIn("SECRET", json.dumps(traces))
            saved = self.client.get(f"{path}/turns/{final['turn_id']}").json()
            self.assertNotIn("één", json.dumps(saved, ensure_ascii=False))
            self.assertNotIn("prompt_text", json.dumps(saved))
        self.assertNotIn("één", json.dumps(self.requests, ensure_ascii=False))

    def test_remote_and_older_pool_keep_base_trace_without_prompt(self):
        path = self.chat()
        [record], _ = self.send(path, response("Old pool"))
        self.assertTrue(self.requests[-1]["return_prompt_text"])
        self.assertNotIn("prompt_text", record["exchange"])
        self.assertEqual(record["exchange"]["response"]["output_text"], "Old pool")
        self.assertEqual(self.client.put(path + "/model", json={"model": "remote"}).status_code, 204)
        [record], _ = self.send(path, response("Remote", metadata={"prompt_text": "SECRET"}))
        self.assertNotIn("return_prompt_text", self.requests[-1])
        self.assertNotIn("SECRET", json.dumps(record))

    def test_prompt_budget_counts_json_escaping_and_expanded_messages(self):
        trace = PoolTrace("none", 0, False)
        payload = {"decoding": {}, "messages": [{"role": "user", "content": "x" * 100}], "return_prompt_text": True}

        def capture(n, info):
            trace.start(payload)
            trace.state = "completed"
            trace.completed = {"metadata": info}
            return trace.event({"number": n})

        prompt = 'é"\\\n☃' * 40
        info = {"prompt_text": prompt}
        first = capture(1, info)["exchange"]
        self.assertEqual(first["prompt_text"], prompt)
        size = len(json.dumps(first, ensure_ascii=False, separators=(",", ":")).encode())
        with patch("app.upstreams.llm.trace.MAX_EXCHANGE_BYTES", size):
            self.assertEqual(capture(2, info)["exchange"]["prompt_text"], prompt)
        with patch("app.upstreams.llm.trace.MAX_EXCHANGE_BYTES", size - 1):
            event = capture(3, info)
            self.assertNotIn("prompt_text", event["exchange"])
            self.assertEqual(event["reuse"], 1)
        for bad in (None, [], {"prompt_text": ""}, {"prompt_text": ["bad"]}, {"prompt_text": "\ud800"}):
            self.assertNotIn("prompt_text", capture(4, bad)["exchange"])

    def test_large_completion_keeps_the_answer_and_prefix_when_prompt_does_not_fit(self):
        traces, final = self.send(self.chat(), response(tool_calls=[PYTHON], metadata={
            "prompt_text": "🙂" * (MAX_EXCHANGE_BYTES // 4),
        }), response("Answer"))
        self.assertEqual(final["type"], "done")
        self.assertNotIn("prompt_text", traces[0]["exchange"])
        self.assertIn("reuse", traces[1])

    def test_prepared_request_matches_with_and_without_capture_after_system_merge(self):
        async def send(capture):
            self.replies.append(response("Done"))
            return [e async for e in Conversation().reply(
                app.state.llm_pool, "Question", trace_pool=capture, uploads=["é.pdf"],
                controls={"ordered_system_messages": False, "reasoning_effort": "low", "can_request_prompt": True},
            )]

        with patch("app.conversation.model.datetime") as clock:
            clock.now.return_value.astimezone.return_value.isoformat.return_value = "2026-01-01"
            ordinary, inspected = asyncio.run(send(False)), asyncio.run(send(True))
        self.assertEqual({**self.requests[0], "return_prompt_text": True}, self.requests[1])
        self.assertEqual(ordinary, [e for e in inspected if e["type"] != "pool_trace"])
        request = inspected[-2]["exchange"]["request"]
        self.assertNotIn("return_prompt_text", request)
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
        trace = PoolTrace("none", 0, True)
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
            self.assertNotIn("prompt_text", exchange)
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
        trace = PoolTrace("minimal", 0, True)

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
