import asyncio
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.agent.history.render import turn_history
from app.agent.tool_loop import Conversation
from app.api.access import GUEST_COOKIE
from app.chats.store import ChatStore
from app.chats.turns import ChatTurn, TurnReasoning
from app.main import app
from app.upstreams.sandbox.client import ProgramResult, SandboxError
from app.upstreams.sandbox.files import Entry
from test_chat_tools import ChatFixture
from test_tool_history import BASH, PYTHON, response


HALF = 32 * 1024


class ReasoningRetentionTests(unittest.TestCase):
    def retain(self, *rounds):
        turn = ChatTurn([], "local")
        buffer = TurnReasoning()
        for chunks in rounds:
            step = {}
            turn.rounds.append(step)
            for chunk in chunks:
                buffer.add(step, chunk)
                self.assertLessEqual(len(buffer.head) + len(buffer.tail), 2 * HALF)
        buffer.finish(turn)
        return turn.reasoning_truncated, [step.get("reasoning") for step in turn.rounds]

    def test_exact_limit_joins_multibyte_character_before_decoding(self):
        chunks = ["a" * (HALF - 1), "🐈", "é", "b" * (HALF - 5)]
        truncated, [record] = self.retain(chunks)
        self.assertFalse(truncated)
        self.assertEqual(record, {"original_bytes": 65536, "head": "".join(chunks), "tail": ""})

    def test_one_extra_byte_moves_both_cuts_inward(self):
        a, b = "a" * (HALF - 1), "b" * (HALF - 2)
        truncated, [record] = self.retain([a, "🐈", b])
        self.assertTrue(truncated)
        self.assertEqual(record, {"original_bytes": 65537, "head": a, "tail": b})

    def test_turn_budget_spans_five_rounds(self):
        sizes = (10, 20, 30, 20, 10)
        truncated, parts = self.retain(*([str(i) * 1024] * size for i, size in enumerate(sizes)))
        self.assertTrue(truncated)
        self.assertEqual([r["original_bytes"] for r in parts], [1024 * n for n in sizes])
        self.assertEqual([len(r["head"]) for r in parts], [10240, 20480, 2048, 20480, 10240])
        self.assertEqual([r["tail"] for r in parts], ["", "", "2" * 2048, "", ""])

    def test_whole_round_in_gap_and_distinct_multibyte_cuts(self):
        a, b = "a" * (HALF - 1), "b" * (HALF - 1)
        truncated, parts = self.retain([a + "é"], [], ["x" * 1_000_000], ["🐈" + b])
        self.assertTrue(truncated)
        self.assertEqual(parts, [
            {"original_bytes": HALF + 1, "head": a, "tail": ""}, None,
            {"original_bytes": 1_000_000, "head": "", "tail": ""},
            {"original_bytes": HALF + 3, "head": "", "tail": b},
        ])


def event(name, **fields):
    return f"event: response.{name}\ndata: {json.dumps(fields)}\n"


class RoundRecordTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.path = self.chat()
        self.owner = self.store.owner(self.client.cookies[GUEST_COOKIE])

    def restored(self):
        [turn] = ChatStore(self.store.path).turns(self.owner, self.path.rsplit("/", 1)[1])
        return turn

    def test_live_loop_keeps_full_reasoning_but_storage_prefers_stream_and_bounds_the_turn(self):
        self.set_settings(self.path, "full")
        streamed = "a" * HALF + "hidden-middle" + "b" * HALF
        completed = streamed + " completion only"
        self.replies.extend([
            event("reasoning_text.delta", delta=streamed) + response(tool_calls=[PYTHON], reasoning_text=completed),
            response("Done.", reasoning_text="é"),
        ])
        result = self.client.post(self.path + "/messages", json={"text": "Question"})
        events = [json.loads(line) for line in result.text.splitlines()]
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[1]["text"], streamed)
        self.assertEqual(self.requests[-1]["messages"][-2]["reasoning_content"], completed)
        turn = self.restored()
        self.assertTrue(turn.reasoning_truncated)
        first, final = turn.rounds
        self.assertEqual(first["reasoning"], {
            "original_bytes": len(streamed), "head": "a" * HALF, "tail": "b" * (HALF - 2),
        })
        self.assertEqual(final["reasoning"], {"original_bytes": 2, "head": "é", "tail": ""})
        self.assertNotIn("hidden-middle", turn.to_json())
        app.state.conversations.clear()
        self.replies.append(response("Again."))
        self.client.post(self.path + "/messages", json={"text": "Repeat"})
        self.assertEqual(self.requests[-1]["messages"][:-2], turn.messages)
        self.assertNotIn("reasoning", repr(turn.messages))

    @patch("app.agent.tool_loop.SANDBOX_CHAT_JSON", False)
    def test_failed_final_stream_keeps_partial_reasoning_without_an_assistant_message(self):
        self.set_settings(self.path, "none")
        self.replies.extend([
            response(tool_calls=[PYTHON]),
            event("reasoning_text.delta", delta="Part ") + event("reasoning_text.delta", delta="é")
            + event("failed", error={"message": "provider detail"}),
        ])
        self.client.post(self.path + "/messages", json={"text": "Question"})
        turn = self.restored()
        self.assertEqual(turn.status, "failed")
        self.assertEqual(turn.rounds[-1], {"number": 2, "status": "failed",
                                           "transcript": {"state": "server"},
                                           "reasoning": {"original_bytes": 7, "head": "Part é", "tail": ""}})
        self.assertNotIn("provider detail", turn.to_json())
        self.assertNotIn("Part", self.client.get(self.path).text)

    def test_failed_completion_captures_reasoning_before_output_limit_error(self):
        self.replies.append(response(reasoning_text="No room left.", finish_reason="length"))
        self.client.post(self.path + "/messages", json={"text": "Question"})
        turn = self.restored()
        self.assertEqual(turn.status, "failed")
        self.assertEqual(turn.rounds[0]["reasoning"]["head"], "No room left.")
        self.assertEqual(turn.rounds[0]["finish_reason"], "length")
        self.assertNotIn("answer_truncated", turn.for_browser())
        self.assertFalse(turn_history(turn, "full"))

    def test_output_limit_after_text_is_recorded_without_changing_the_answer(self):
        key = str(uuid4())
        self.replies.append(response("Part of an answer.", finish_reason="length"))
        reply = self.client.post(self.path + "/messages", json={"text": "Question", "request_id": key})
        events = [json.loads(line) for line in reply.text.splitlines()]
        self.assertEqual([e["type"] for e in events], ["model_round", "delta", "done"])
        self.assertTrue(events[-1]["answer_truncated"])
        app.state.conversations.clear()
        [saved] = self.client.get(self.path).json()["turns"]
        [recovered] = self.client.post(f"{self.path}/replies/{key}/status").json()["turns"]
        self.assertEqual(recovered, saved)
        self.assertTrue(saved["answer_truncated"])
        turn = self.restored()
        self.assertEqual(turn.status, "completed")
        self.assertEqual(turn.rounds[0]["finish_reason"], "length")
        self.assertEqual(turn.assistant, "Part of an answer.")
        self.assertNotIn("finish_reason", repr([turn.for_browser(), turn_history(turn, "full")]))
        self.assertNotIn("answer_truncated", turn.to_json())
        self.replies.append(response("Rest of the answer.", finish_reason="stop"))
        follow_up = self.client.post(self.path + "/messages", json={"text": "Continue."})
        self.assertNotIn("answer_truncated", follow_up.text)
        self.assertEqual(self.requests[-1]["messages"][1], {"role": "assistant", "content": "Part of an answer."})

    def test_only_the_last_round_can_mark_an_answer_as_shortened(self):
        self.replies.extend([response("Checking.", finish_reason="length", tool_calls=[PYTHON]),
                             response("Finished.", finish_reason="stop")])
        stream = self.client.post(self.path + "/messages", json={"text": "Question"})
        self.assertNotIn("answer_truncated", stream.text)
        self.assertNotIn("answer_truncated", self.restored().for_browser())

    def test_saves_only_reported_numeric_measurements_with_the_resolved_thinking_level(self):
        metrics = {"engine_prompt_tokens": 12, "engine_output_tokens": 5, "engine_context_window": 4096,
                   "engine_reasoning_tokens": 0, "pool_total_wall_ms": 52.5, "gpu_time_to_first_token_ms": 2}
        invalid = {"engine_cached_prompt_tokens": True, "engine_queue_wait_ms": -2, "engine_total_wall_ms": "3",
                   "gpu_generate_total_ms": float("inf"), "engine_tokens_per_second": None, "trace": "private"}
        self.replies.extend([
            event("metrics", metrics={**metrics, **invalid}) + response(tool_calls=[PYTHON], finish_reason="tool_calls"),
            response("Done.", finish_reason="private text"),
        ])
        controls = {"reasoning_default": "xhigh", "reasoning_efforts": ["none", "xhigh"], "thinking_modes": [],
                    "max_output_tokens": 8192, "ordered_system_messages": True, "tool_loop_reasoning": "always"}
        with patch("app.api.models.require_loaded_model", return_value=controls):
            stream = self.client.post(self.path + "/messages", json={"text": "Check"})
        turn = self.restored()
        self.assertEqual([request["reasoning_effort"] for request in self.requests], ["xhigh", "xhigh"])
        self.assertEqual(turn.thinking, "xhigh")
        self.assertEqual(turn.rounds[0]["metrics"], metrics)
        self.assertEqual(turn.rounds[0]["finish_reason"], "tool_calls")
        self.assertNotIn("finish_reason", turn.rounds[1])
        self.assertNotIn("metrics", turn.rounds[1])
        self.assertNotIn("private", turn.to_json())
        self.assertNotIn("pool_total_wall_ms", stream.text + self.client.get(self.path).text)
        self.assertIn('"used": 17', stream.text)

    def test_voice_collects_metrics_without_enabling_text_batching(self):
        metrics = {"engine_reasoning_tokens": 17}
        self.replies.append(event("metrics", metrics=metrics) + response("Spoken.", reasoning_text="Thinking."))

        async def run():
            chat = Conversation(model="local")
            events = [e async for e in chat.reply(app.state.llm_pool, "Hi", spoken=True, response_id="voice",
                                                  controls={"thinking": "enabled"})]
            self.assertEqual(events[-1]["type"], "done")
            return chat.finish_playback("voice", interrupted=False, text_only=True)

        turn = asyncio.run(run())
        self.assertNotIn("stream_batch_ms", self.requests[0])
        self.assertEqual(turn.thinking, "enabled")
        self.assertEqual(turn.rounds[0]["metrics"], metrics)
        self.assertEqual(turn.rounds[0]["reasoning"]["head"], "Thinking.")

    def test_tool_timing_includes_file_load_and_save_on_each_side_of_admission(self):
        now = 0

        async def load():
            nonlocal now
            now += 0.1
            return ()

        async def run(deadline, *, on_admitted, **kwargs):
            nonlocal now
            now += 0.042
            on_admitted()
            now += 0.8
            return ProgramResult("", output=(Entry("output/x", b"report", 1),))

        async def save(previous, output):
            nonlocal now
            now += 0.023

        self.runner.run.side_effect = run
        self.offer_calls(PYTHON)
        with (patch("app.agent.tools.contract.monotonic", lambda: now),
              patch("app.agent.tools.bash.monotonic", lambda: now),
              patch("app.chats.files.ChatFiles.load", side_effect=load),
              patch("app.chats.files.ChatFiles.save", side_effect=save)):
            self.client.post(self.path + "/messages", json={"text": "Question"})
        [tool] = self.restored().tool_outcomes
        self.assertEqual((tool["wait_ms"], tool["run_ms"], tool["files"]), (142, 823, "changed"))

    def test_refusal_before_admission_records_only_wait_time(self):
        self.runner.run.side_effect = SandboxError("Queue full.")
        self.offer_calls(PYTHON)
        with patch("app.agent.tools.contract.monotonic", side_effect=[100, 100.25]):
            self.client.post(self.path + "/messages", json={"text": "Question"})
        turn = self.restored()
        [tool] = turn.tool_outcomes
        self.assertEqual((tool["outcome"], tool["wait_ms"]), ("failed", 250))
        self.assertNotIn("run_ms", tool)
        self.assertEqual(turn.tool_activity[0]["error"], "Queue full.")

    def test_shortened_result_and_error_round_trip_by_call_id(self):
        self.runner.run.side_effect = [
            ProgramResult("partial", exit_code=None, stdout_truncated=True, stop_reason="output_limit"),
            ProgramResult("", "ValueError: detail\n", 1),
        ]
        self.offer_calls(BASH, PYTHON)
        self.client.post(self.path + "/messages", json={"text": "Check"})
        turn = self.restored()
        live = self.requests[-1]["messages"][2:]
        self.assertEqual(turn.messages[1], live[0])
        for saved, sent in zip(turn.messages[2:4], live[1:], strict=True):
            self.assertEqual(saved["tool_call_id"], sent["tool_call_id"])
            self.assertEqual({**json.loads(saved["content"]), "code_calls_remaining": 6}, json.loads(sent["content"]))
        self.assertEqual([(t["call_id"], t["outcome"], t["truncated"]) for t in turn.tool_outcomes],
                         [("b", "failed", True), ("p", "exit 1", False)])
        self.assertTrue(json.loads(turn.messages[2]["content"])["stopped"])
        stopped, error = turn.tool_activity
        self.assertEqual((stopped["status"], stopped["truncated"], stopped["stopped"]), ("failed", True, True))
        self.assertEqual(error["status"], "completed")
        self.assertNotIn("detail", repr(turn.for_browser()))
        self.assertIn("ValueError: detail", json.loads(turn.messages[3]["content"])["stderr"])
        self.assertEqual(turn_history(turn, "full"), turn.messages)
