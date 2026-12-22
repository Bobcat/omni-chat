import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app import config, prompts
from app.conversation.controller import Conversation
from app.conversation.store import ChatStore
from app.conversation.temporary import Session
from app.conversation.tool_selection import select_reply_tools
from app.main import app
from app.tools.contract import ToolError
from app.tools.web_search import WebSearch
from app.upstreams.sandbox.client import ProgramResult, SandboxError
from test_chat_tools import ChatFixture


def call(key, name, **arguments):
    return {"id": key, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def response(text="", **completed):
    delta = f'event: response.output_text.delta\ndata: {json.dumps({"delta": text})}\n' if text else ""
    return delta + f"event: response.completed\ndata: {json.dumps(completed)}\n"


PYTHON = call("p", "run_python", code="print(100 * 10)")
BASH = call("b", "bash", command="echo private")
SEARCH = call("s", "web_search", query="private", language="en")
MODE = "app.conversation.controller.TOOL_HISTORY_MODE"


class ToolHistoryTests(ChatFixture):
    def ask(self, chat, text, answer):
        self.replies.append(response(answer))
        stream = self.client.post(f"{chat}/messages", json={"text": text})
        self.assertIn('"type": "done"', stream.text)
        self.assertNotIn("[Tools used:", stream.text)
        return self.requests[-1]["messages"]

    def test_server_setting_defaults_to_none_and_rejects_unknown_modes(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        (directory / "settings.json").write_bytes((config.CONFIG_DIR / "settings.json").read_bytes())
        with patch.object(config, "CONFIG_DIR", directory):
            self.assertEqual(config._process_settings()[-1], "none")
            (directory / "local.json").write_text('{"tool_history_mode": "minimal"}')
            self.assertEqual(config._process_settings()[-1], "minimal")
            for mode in ("full", "placeholder", None, True, "minmal"):
                (directory / "local.json").write_text(json.dumps({"tool_history_mode": mode}))
                with self.assertRaisesRegex(ValueError, "tool_history_mode"):
                    config._process_settings()

    def test_number_only_answer_live_restored_and_after_switching_models(self):
        self.runner.run.return_value = ProgramResult("1000\n")
        chat = self.chat()
        with patch(MODE, "none"):
            self.replies.append(response(tool_calls=[PYTHON]))
            self.ask(chat, "100 × 10?", "1000")
            self.assertEqual(self.ask(chat, "Explain.", "Multiplication.")[1]["content"], "1000")
        expected = [
            {"role": "user", "content": "100 × 10?"},
            {"role": "assistant", "content": "[Tools used: run_python (succeeded)]\n\n1000"},
            {"role": "user", "content": "Explain."},
            {"role": "assistant", "content": "Multiplication."},
        ]
        for model in ("remote", "local"):
            with patch(MODE, "minimal"):
                self.assertEqual(self.client.put(f"{chat}/model", json={"model": model}).status_code, 204)
                self.assertEqual(self.ask(chat, "Again.", "OK")[:-2], expected)
                self.assertEqual(self.requests[-1]["allow_remote"], model == "remote")
                expected.extend([{"role": "user", "content": "Again."}, {"role": "assistant", "content": "OK"}])
            app.state.conversations.clear()
        with patch(MODE, "none"):
            self.assertEqual(self.ask(chat, "Why?", "OK")[1], {"role": "assistant", "content": "1000"})
        turn = self.client.get(chat).json()["turns"][0]
        self.assertNotIn("tool_outcomes", turn)
        self.assertEqual(turn["assistant"], "1000")

    @patch(MODE, "minimal")
    def test_mixed_batches_keep_full_loop_and_only_ordered_outcomes_on_follow_up(self):
        chat = self.chat()
        app.state.bash_enabled = True
        search = app.state.web_search = WebSearch(None)
        search.search = AsyncMock(side_effect=ToolError("Service stopped.", cancelled=True))
        self.runner.run.side_effect = [
            SandboxError("A previous job was cancelled."), ProgramResult("private", exit_code=7),
            ProgramResult("secret"), ProgramResult("", exit_code=None, stop_reason="cancelled"),
        ]
        self.assertEqual(self.client.put(f"{chat}/model", json={"model": "remote"}).status_code, 204)
        first = [PYTHON, SEARCH, BASH]
        second = [{**PYTHON, "id": "p2"}, {**BASH, "id": "b2"}]
        self.replies.extend([response("Checking.", tool_calls=first, reasoning_text="Reasoning."),
                             response("Retrying.", tool_calls=second)])
        active = self.ask(chat, "Check.", "Done.")
        self.assertEqual([m["tool_calls"] for m in active if "tool_calls" in m], [first, second])
        self.assertEqual(active[2]["reasoning_content"], "Reasoning.")
        self.assertEqual([json.loads(m["content"]) for m in active if m["role"] == "tool"], [
            {"error": "A previous job was cancelled."}, {"error": "Service stopped."},
            {"stdout": "private", "stderr": "", "exit_code": 7}, {"stdout": "secret"},
            {"error": "Bash was cancelled."},
        ])
        self.assertNotIn("[Tools used:", json.dumps(active))
        with self.store._connect() as db:
            outcomes = json.loads(db.execute("SELECT tool_outcomes FROM turns").fetchone()[0])
            db.execute("UPDATE turns SET tool_activity = '[]'")
        self.assertEqual(outcomes, [
            {"name": name, "outcome": status} for name, status in (
                ("run_python", "failed"), ("web_search", "cancelled"), ("bash", "exit 7"),
                ("run_python", "succeeded"), ("bash", "cancelled"),
            )
        ])
        for restore in (False, True):
            if restore:
                app.state.conversations.clear()
            self.assertEqual(self.ask(chat, "Explain.", "OK")[:2], [
                {"role": "user", "content": "Check."},
                {"role": "assistant", "content": (
                    "[Tools used: run_python (failed), web_search (cancelled), bash (exit 7), "
                    "run_python (succeeded), bash (cancelled)]\n\nChecking.\n\nRetrying.\n\nDone."
                )},
            ])

    @patch(MODE, "minimal")
    def test_output_limit_stop_differs_from_truncated_success(self):
        chat = self.chat()
        self.runner.run.side_effect = [
            ProgramResult("partial", exit_code=None, stop_reason="output_limit"),
            ProgramResult("partial", stdout_truncated=True),
        ]
        self.replies.append(response(tool_calls=[PYTHON, {**PYTHON, "id": "p2"}]))
        self.ask(chat, "Try.", "OK")
        self.assertEqual(self.ask(chat, "Explain.", "OK")[1]["content"],
                         "[Tools used: run_python (failed), run_python (succeeded)]\n\nOK")

    @patch(MODE, "minimal")
    def test_preparation_failure_and_rejected_names_preserve_order_without_inserting_model_text(self):
        chat = self.chat()
        search = app.state.web_search = WebSearch(None)
        search.prepare = Mock(side_effect=ToolError("Unavailable"))
        self.replies.extend([response(tool_calls=[PYTHON, SEARCH]),
                             response(tool_calls=[call("bad", "x]\n\nprivate")])])
        self.ask(chat, "Try.", "OK")
        self.assertEqual(self.ask(chat, "Explain.", "OK")[1]["content"],
                         "[Tools used: run_python (succeeded), web_search (failed), unknown_tool (failed)]\n\nOK")


@patch(MODE, "minimal")
class InterruptedHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = ChatStore(Path(self.enterContext(TemporaryDirectory())) / "chats.db")
        self.owner, _ = self.store.create_chat(None, "chat", "local")
        self.chat = Conversation(save_turn=lambda turn: self.store.save_turn(self.owner, "chat", turn))
        self.runner = SimpleNamespace(available=True, run=AsyncMock(side_effect=[
            ProgramResult("private"), ProgramResult("", exit_code=None, stop_reason="cancelled"),
        ]))

    async def check_history(self, text):
        restored = Conversation()
        restored.restore(self.store.turns(self.owner, "chat"))
        for chat in (self.chat, restored):
            async def stream_reply(messages, **kwargs):
                self.assertEqual(messages[:-2], [
                    {"role": "user", "content": "Start."}, {"role": "assistant", "content": text},
                ])
                yield "OK"

            events = [event async for event in chat.reply(SimpleNamespace(stream_reply=stream_reply), "Next.")]
            self.assertEqual(events[-1], {"type": "done"})

    async def test_stop_with_later_results_and_first_call_still_waiting(self):
        async def stream_reply(*args, **kwargs):
            yield [SEARCH, PYTHON, BASH]

        search = WebSearch(None)
        started = asyncio.Event()

        async def wait_for_search(_):
            started.set()
            await asyncio.Event().wait()

        search.search = wait_for_search
        handlers = select_reply_tools(search, owner=self.owner, runner=self.runner, allow_bash=True)
        events = self.chat.reply(SimpleNamespace(stream_reply=stream_reply), "Start.", handlers=handlers)
        for _ in range(4):
            await anext(events)
        pending = asyncio.create_task(anext(events))
        await asyncio.wait_for(started.wait(), timeout=1)
        self.assertEqual(self.runner.run.await_count, 2)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        [turn] = self.store.turns(self.owner, "chat")
        self.assertTrue(turn.interrupted)
        self.assertEqual(turn.assistant, "")
        with patch(MODE, "none"):
            self.assertEqual(self.chat._model_history()[1]["content"], prompts.INTERRUPTED_MARKER)
        await self.check_history("[Tools used: run_python (succeeded), bash (cancelled)]\n\n[Reply interrupted]")

    async def test_temporary_limit_during_stop_preserves_cancellation_and_generator_close(self):
        async def stream_reply(*args, **kwargs):
            yield [SEARCH, PYTHON]

        async def slow_search(_):
            await asyncio.Event().wait()

        search = WebSearch(None)
        search.search = slow_search
        completed = {"type": "tool_call", "id": "p", "name": "run_python", "round": 1, "status": "completed"}
        # Leave space for either no activity or exactly the late result, but never its outcome.
        for remaining in (0, len(json.dumps(completed, separators=(",", ":")))):
            for close in (False, True):
                with self.subTest(remaining=remaining, close=close):
                    session = Session(self.owner)
                    runner = SimpleNamespace(available=True, run=AsyncMock(return_value=ProgramResult("1000")))
                    handlers = select_reply_tools(search, owner=self.owner, runner=runner)
                    events = session.reply(SimpleNamespace(stream_reply=stream_reply), model="local",
                                           text="Start.", request_id="r", controls={}, handlers=handlers)
                    for _ in range(3):
                        await anext(events)
                    await asyncio.sleep(0)
                    runner.run.assert_awaited_once()
                    session.used = config.LIMITS.temporary_content_bytes - remaining
                    if close:
                        await events.aclose()
                    else:
                        pending = asyncio.create_task(anext(events))
                        await asyncio.sleep(0)
                        pending.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await pending
                    self.assertFalse(session.chat.active or session.chat.messages or session.turns)

    async def stop_voice(self, played):
        async def stream_reply(messages, **kwargs):
            if messages[-1]["role"] == "user":
                yield [PYTHON]
            else:
                yield "Spoken. Unplayed."

        handlers = select_reply_tools(None, owner=self.owner, runner=self.runner)
        async for _ in self.chat.reply(SimpleNamespace(stream_reply=stream_reply), "Start.",
                                       spoken=True, response_id="voice", handlers=handlers):
            pass
        self.chat.playback.segments.extend(["Spoken.", "Unplayed."])
        self.chat.mark_played("voice", played)
        self.chat.finish_playback("voice", interrupted=True)

    async def test_voice_stop_before_playback_keeps_completed_calls(self):
        await self.stop_voice(0)
        await self.check_history("[Tools used: run_python (succeeded)]\n\n[Reply interrupted]")

    async def test_voice_stop_commits_only_played_text_and_completed_calls(self):
        await self.stop_voice(1)
        await self.check_history("[Tools used: run_python (succeeded)]\n\nSpoken.\n\n[Reply interrupted]")

    async def test_timeout_after_a_completed_call_does_not_commit(self):
        async def stream_reply(messages, **kwargs):
            if messages[-1]["role"] == "user":
                yield [PYTHON]
            else:
                raise TimeoutError

        handlers = select_reply_tools(None, owner=self.owner, runner=self.runner)
        events = [e async for e in self.chat.reply(SimpleNamespace(stream_reply=stream_reply), "Start.", handlers=handlers)]
        self.assertEqual(events[-1]["type"], "error")
        self.assertFalse(self.chat.messages or self.store.turns(self.owner, "chat"))
