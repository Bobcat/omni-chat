import json
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from app.agent.history.tokens import prose_tokens, result_budget
from app.agent.tool_loop import Conversation
from app.agent.tools.bash import Bash
from app.upstreams.sandbox.client import ProgramResult
from test_sandbox_pool_client import CALL


GAP = re.compile(r"\n\[\.\.\. output shortened, (at least )?(\d+) bytes omitted \.\.\.\]\n")


def size(text):
    return prose_tokens(json.dumps(text, ensure_ascii=False))


def finish(limit=256, **fields):
    bash = Bash(SimpleNamespace(available=True), owner="owner")
    bash.limit_output(limit, prose_tokens)
    return bash.finish(ProgramResult(**fields)).payload


class BashOutputTests(unittest.IsolatedAsyncioTestCase):
    def assert_shortened(self, text, original, *, at_least=False):
        head, prefix, omitted, tail = GAP.split(text)
        self.assertTrue(original.startswith(head) and original.endswith(tail))
        self.assertEqual(len((head + tail).encode()) + int(omitted), len(original.encode()))
        self.assertEqual(bool(prefix), at_least)
        return head, tail

    def test_budget_follows_the_context_window(self):
        for window, expected in ((None, 4096), (0, 4096), (32768, 2048), (65536, 4096), (131072, 8192), (262144, 8192)):
            self.assertEqual(result_budget(window), expected)

    def test_output_within_the_budget_stays_the_same(self):
        for text in ("", "done\n", "é" * 400, "\\\"" * 100):
            limit = size(text) + size("")
            self.assertEqual(finish(limit, stdout=text), {"stdout": text, "stderr": "", "exit_code": 0})
            if text:
                self.assertTrue(finish(limit - 1, stdout=text)["truncated"])

    def test_long_output_keeps_whole_lines_at_both_ends(self):
        text = "first\n" + "".join(f"PASS check {i:03d}\n" for i in range(300)) + "ALL_OK\n"
        payload = finish(stdout=text)
        head, tail = self.assert_shortened(payload["stdout"], text)
        self.assertTrue(head.startswith("first\nPASS") and re.search(r"PASS check \d{3}$", head))
        self.assertTrue(tail.startswith("PASS check") and tail.endswith("\nALL_OK\n"))
        self.assertEqual((payload["truncated"], payload["stopped"], payload["stdout_truncated"], payload["stderr_truncated"]),
                         (True, False, True, False))

    def test_any_text_fits_and_keeps_both_ends(self):
        for text in ("a" * 5000, "é😀" * 2000, "\\\"\t" * 2000, "x\n" + "b" * 5000, "b" * 5000 + "\nx", "\n" * 5000, "1,2;" * 2000):
            for limit in (256, 257, 1000):
                payload = finish(limit, stdout=text)
                head, tail = self.assert_shortened(payload["stdout"], text)
                self.assertLessEqual(size(payload["stdout"]) + size(""), limit)
                self.assertGreater(min(size(head), size(tail)), limit // 5)

    def test_stderr_gets_a_quarter_and_what_stdout_leaves(self):
        warnings = "warning: old call\n" * 500
        rows = "row 12 value 34\n" * 500
        for stdout, low, high in (("", 230, 256), ("ok\n" * 40, 120, 200), (rows, 48, 64)):
            payload = finish(stdout=stdout, stderr=warnings + "ValueError: x\n", exit_code=1)
            self.assertTrue(payload["stderr"].endswith("ValueError: x\n"))
            self.assertTrue(low <= size(payload["stderr"]) <= high, size(payload["stderr"]))
            self.assertLessEqual(size(payload["stdout"]) + size(payload["stderr"]), 256)
            self.assertEqual(payload["stdout_truncated"], stdout == rows)
        self.assertGreater(size(payload["stdout"]), 170)

    def test_count_is_a_minimum_when_the_pool_shortened_the_same_stream(self):
        text = "a\n" * 2000 + "\n[... output shortened, 900 bytes omitted ...]\n" + "b\n" * 2000
        payload = finish(stdout=text, stderr="c\n" * 2000, stdout_truncated=True, exit_code=None, stop_reason="output_limit")
        self.assert_shortened(payload["stdout"], text, at_least=True)
        self.assert_shortened(payload["stderr"], "c\n" * 2000)
        self.assertTrue(payload["stopped"] and payload["stdout_truncated"] and payload["stderr_truncated"])

    async def test_reply_uses_the_budget_of_the_current_model(self):
        text = "".join(f"PASS check {i:04d}\n" for i in range(900)) + "ALL_OK\n"
        for window, limit in ((32768, 2048), (None, 4096), (262144, 8192)):
            sent = []

            async def stream_reply(messages, **kwargs):
                if messages[-1]["role"] != "tool":
                    yield CALL
                else:
                    sent.append(json.loads(messages[-1]["content"])["stdout"])
                    yield "Done."

            bash = Bash(SimpleNamespace(available=True, run=AsyncMock(return_value=ProgramResult(text))), owner="owner")
            chat = Conversation()
            controls = {"context_limit_tokens": window} if window else {}
            async for event in chat.reply(SimpleNamespace(stream_reply=stream_reply), "Check.", handlers=[bash], controls=controls):
                self.assertNotEqual(event["type"], "error", event)
            stored = json.loads(next(m["content"] for m in chat.turns[0].messages if m["role"] == "tool"))
            self.assertEqual(sent, [stored["stdout"]])
            self.assertTrue(stored["stdout"].endswith("\nALL_OK\n"))
            self.assertLessEqual(size(stored["stdout"]), limit)
            self.assertEqual("truncated" in stored, size(text) > limit - size(""))
