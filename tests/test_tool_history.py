import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app import config
from app.agent.history.render import model_history, turn_history
from app.agent.prompts import history as history_prompts
from app.agent.prompts import reply as reply_prompts
from app.agent.temporary import Session
from app.agent.tool_loop import Conversation
from app.agent.tools.available import select_reply_tools
from app.agent.tools.contract import Completed, ToolError
from app.agent.tools.web_search import SearchResult, WebSearch
from app.chats.store import ChatStore
from app.main import app
from app.upstreams.sandbox.client import ProgramResult, SandboxError
from app.upstreams.sandbox.files import Entry
from test_chat_tools import ChatFixture


def budget(count):
    return config.LIMITS.model_copy(update={"code_calls_per_reply": count})


def call(key, name, **arguments):
    return {"id": key, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def response(text="", **completed):
    delta = f'event: response.output_text.delta\ndata: {json.dumps({"delta": text})}\n' if text else ""
    return delta + f"event: response.completed\ndata: {json.dumps(completed)}\n"


PYTHON = call("p", "bash", command="python3 -c 'print(100 * 10)'")
BASH = call("b", "bash", command="echo private")
SEARCH = call("s", "web_search", query="private", language="en")
MODE = "app.agent.tool_loop.TOOL_HISTORY_MODE"


class ToolHistoryTests(ChatFixture):
    def ask(self, chat, text, answer):
        self.replies.append(response(answer))
        stream = self.client.post(f"{chat}/messages", json={"text": text})
        self.assertIn('"type": "done"', stream.text)
        self.assertNotIn("[Tools used:", stream.text)
        return self.requests[-1]["messages"]

    def test_server_setting_defaults_to_auto_and_rejects_unknown_modes(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        (directory / "settings.json").write_bytes((config.CONFIG_DIR / "settings.json").read_bytes())
        with patch.object(config, "CONFIG_DIR", directory):
            self.assertEqual(config._process_settings()[-1], "auto")
            for mode in ("auto", "none", "minimal", "placeholder", "full"):
                (directory / "local.json").write_text(json.dumps({"tool_history_mode": mode}))
                self.assertEqual(config._process_settings()[-1], mode)
            for mode in (None, True, "minmal"):
                (directory / "local.json").write_text(json.dumps({"tool_history_mode": mode}))
                with self.assertRaisesRegex(ValueError, "tool_history_mode"):
                    config._process_settings()

    def test_history_tools_require_an_explicit_boolean(self):
        settings = json.loads((config.CONFIG_DIR / "settings.json").read_text())
        self.assertIs(settings["history_tools"], False)
        for value in (True, False, 1, None, "false"):
            with patch.object(config, "load_settings", return_value={**settings, "history_tools": value}):
                if type(value) is bool:
                    self.assertIs(config._process_settings()[2], value)
                else:
                    with self.assertRaisesRegex(ValueError, "history_tools"):
                        config._process_settings()

    @patch("app.agent.tool_loop.HISTORY_TOOLS", False)
    def test_exact_history_and_storage_across_modes_and_model_switches(self):
        for mode in ("none", "minimal", "placeholder", "full"):
            with self.subTest(mode=mode), patch(MODE, mode):
                chat = self.chat()
                self.runner.run.return_value = ProgramResult("1000\n")
                self.replies.append(response(tool_calls=[PYTHON]))
                active = self.ask(chat, "100 × 10?", "1000")
                pair = [
                    {"role": "assistant", "content": "", "tool_calls": [PYTHON]},
                    {"role": "tool", "tool_call_id": "p", "content": '{"stdout": "1000\\n", "stderr": "", "exit_code": 0}'},
                ]
                self.assertEqual(active[-2], pair[0])
                self.assertEqual(json.loads(active[-1]["content"]), {"stdout": "1000\n", "stderr": "", "exit_code": 0, "code_calls_remaining": 7})
                with self.store._connect() as db:
                    raw = db.execute("SELECT record FROM turns ORDER BY id DESC LIMIT 1").fetchone()[0]
                self.assertEqual(json.loads(raw)["messages"][1:3], pair)
                turn = self.client.get(chat).json()["turns"][0]
                self.assertEqual(turn["assistant"], "1000")
                self.assertNotRegex(json.dumps(turn), "tool_calls|rounds|stdout|print")
                expected = [{"role": "user", "content": "100 × 10?"}]
                if mode == "placeholder":
                    pair[1]["content"] = "[Tool succeeded. Result omitted.]"
                if mode in ("placeholder", "full"):
                    expected.extend(pair)
                prefix = "[Tools used: bash (succeeded)]\n\n" if mode == "minimal" else ""
                expected.append({"role": "assistant", "content": prefix + "1000"})
                for model in ("local", "remote", "local"):
                    self.assertEqual(self.client.put(f"{chat}/model", json={"model": model}).status_code, 204)
                    self.assertEqual(self.ask(chat, "Again.", "OK")[:-2], expected)
                    self.assertEqual(self.requests[-1]["allow_remote"], model == "remote")
                    expected.extend([{"role": "user", "content": "Again."}, {"role": "assistant", "content": "OK"}])
                    if model == "remote":
                        app.state.conversations.clear()
                        app.state.chat_store = ChatStore(self.store.path)
                self.assertEqual(self.client.delete(chat).status_code, 204)
                with self.store._connect() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM turns").fetchone()[0], 0)

    @patch(MODE, "full")
    def test_local_reasoning_is_saved_per_round_and_only_sent_during_the_active_turn(self):
        chat = self.chat()
        second = {**PYTHON, "id": "p2"}
        self.replies.extend([
            'event: response.reasoning_text.delta\ndata: {"delta":"First step."}\n'
            + response(tool_calls=[PYTHON], reasoning_text="First step."),
            response("Checking.", tool_calls=[second], reasoning_text="Second step."),
        ])
        active = self.ask(chat, "Check.", "Done.")
        self.assertFalse(self.requests[-1]["allow_remote"])
        first = {"role": "assistant", "content": "", "tool_calls": [PYTHON], "reasoning_content": "First step."}
        self.assertEqual(self.requests[-2]["messages"][-2], first)
        self.assertEqual(active[2::2], [
            first,
            {"role": "assistant", "content": "Checking.", "tool_calls": [second], "reasoning_content": "Second step."},
        ])
        self.assertEqual([m["tool_call_id"] for m in active[3::2]], ["p", "p2"])
        with self.store._connect() as db:
            record = json.loads(db.execute("SELECT record FROM turns").fetchone()[0])
        self.assertEqual([step.get("reasoning") for step in record["rounds"]], [
            {"original_bytes": 11, "head": "First step.", "tail": ""},
            {"original_bytes": 12, "head": "Second step.", "tail": ""}, None,
        ])
        self.assertNotIn("step.", self.client.get(chat).text)
        app.state.conversations.clear()
        history = self.ask(chat, "Next.", "OK")
        self.assertEqual([m["tool_calls"] for m in history if "tool_calls" in m], [[PYTHON], [second]])
        self.assertNotIn("reasoning_content", json.dumps(history))
        self.assertNotIn("step.", json.dumps(history))

    def test_model_policy_controls_only_prior_reasoning_in_open_and_closed_requests(self):
        second = {**PYTHON, "id": "p2"}
        for policy in ("always", "except_when_closed", "never"):
            with self.subTest(policy=policy), patch("app.agent.tools.bash.LIMITS", budget(2)):
                self.tool_loop_reasoning = policy
                chat = self.chat()
                self.set_settings(chat, "auto", False)
                self.replies.extend([
                    response(tool_calls=[PYTHON], reasoning_text="First."),
                    response("Checking.", tool_calls=[second], reasoning_text="Second."),
                ])
                closed = self.ask(chat, "Calculate.", "Done.")
                opened = self.requests[-2]["messages"]
                self.assertTrue(self.requests[-2]["tools"])
                self.assertEqual(self.requests[-1]["tools"], self.requests[-2]["tools"])
                self.assertEqual(self.requests[-1]["tool_choice"], "none")
                self.assertNotIn("tool_loop_reasoning", self.requests[-1])
                self.assertEqual(opened[2].get("reasoning_content"), None if policy == "never" else "First.")
                self.assertEqual([m["reasoning_content"] for m in closed if "reasoning_content" in m],
                                 ["First.", "Second."] if policy == "always" else [])
                self.assertEqual([m["content"] for m in closed[2::2]], ["", "Checking."])
                self.assertEqual([m["tool_calls"] for m in closed[2::2]], [[PYTHON], [second]])
                self.assertEqual([m["tool_call_id"] for m in closed[3::2]], ["p", "p2"])
                results = [json.loads(m["content"]) for m in closed[3::2]]
                self.assertEqual([result["stdout"] for result in results], ["2\n"] * 2)
                self.assertEqual([result["code_calls_remaining"] for result in results], [1, 0])
                self.assertEqual(results[-1]["tool_status"], reply_prompts.TOOLS_CLOSED)
                with self.store._connect() as db:
                    row = db.execute("SELECT record FROM turns ORDER BY id DESC LIMIT 1").fetchone()
                rounds = json.loads(row[0])["rounds"]
                self.assertEqual([s["reasoning"]["head"] for s in rounds[:2]], ["First.", "Second."])
                self.assertEqual([s.get("prior_reasoning_omitted", False) for s in rounds],
                                 [False, policy == "never", policy != "always"])

    def test_last_allowed_round_is_for_an_answer_only(self):
        limits = config.LIMITS.model_copy(update={"max_reply_rounds": 2})
        for last, expected in ((response("Done."), "done"), (response(tool_calls=[BASH]), "error"),
                               (response(finish_reason="stop"), "error")):
            with self.subTest(last=last), patch("app.agent.tool_loop.LIMITS", limits):
                chat = self.chat()
                self.requests.clear()
                self.runner.run.reset_mock()
                self.replies[:] = [response(tool_calls=[PYTHON]), last]
                stream = self.client.post(chat + "/messages", json={"text": "Calculate."})
                self.assertEqual(json.loads(stream.text.splitlines()[-1])["type"], expected)
                self.runner.run.assert_awaited_once()
                first, final = self.requests
                self.assertNotIn("tool_choice", first)
                self.assertEqual(final["tool_choice"], "none")
                self.assertIn(reply_prompts.FINAL_RETRY, final["messages"][-1]["content"])

    def test_single_round_keeps_original_question(self):
        limits = config.LIMITS.model_copy(update={"max_reply_rounds": 1})
        with patch("app.agent.tool_loop.LIMITS", limits):
            messages = self.ask(self.chat(), "What is 2 + 2?", "Four.")
        self.assertEqual(messages[-1], {"role": "user", "content": "What is 2 + 2?"})
        self.assertEqual(self.requests[-1]["tool_choice"], "none")

    def test_closed_tools_allow_one_plain_text_retry_without_execution(self):
        closed_responses = {
            "structured": response(tool_calls=[{**PYTHON, "id": "extra"}]),
            "filtered": response("\n<tool_call><function=bash>extra</function></tool_call>\n"),
            "empty": response(finish_reason="stop"),
            "reasoning": response(reasoning_text="Still thinking.", finish_reason="stop"),
        }
        for kind, closing in closed_responses.items():
            with self.subTest(kind=kind), patch("app.agent.tools.bash.LIMITS", budget(1)):
                chat = self.chat()
                if kind == "structured":
                    self.assertEqual(self.client.put(chat + "/model", json={"model": "remote"}).status_code, 204)
                self.requests.clear()
                self.runner.run.reset_mock()
                self.replies[:] = [response(tool_calls=[PYTHON], reasoning_text="Calculate."), closing, response("Done.")]
                stream = self.client.post(chat + "/messages?dev", json={"text": "Calculate."})
                events = [json.loads(line) for line in stream.text.splitlines()]
                self.assertEqual(events[-1]["type"], "done")
                self.assertEqual(len([e for e in events if e["type"] == "pool_trace"]), 3)
                self.runner.run.assert_awaited_once()
                first, closed, retry = self.requests
                for request in (closed, retry):
                    self.assertEqual(request["tools"], first["tools"])
                    self.assertEqual(request["instructions"], first["instructions"])
                    self.assertEqual(request["tool_choice"], "none")
                    self.assertEqual(request["messages"][2]["reasoning_content"], "Calculate.")
                self.assertIn(reply_prompts.FINAL_RETRY, retry["messages"][-1]["content"])
                with self.store._connect() as db:
                    record = json.loads(db.execute("SELECT record FROM turns ORDER BY id DESC LIMIT 1").fetchone()[0])
                self.assertNotRegex(str(record["messages"]), "calls_remaining|tool_status|<tool_call>|Still thinking")
                if kind != "structured":
                    self.assertNotIn("assistant_message", record["rounds"][1])
                if kind == "reasoning":
                    self.assertEqual(record["rounds"][1]["reasoning"]["head"], "Still thinking.")

    def test_closed_retry_is_bounded_even_after_a_visible_preamble(self):
        for last in (response(finish_reason="stop"), response(tool_calls=[{**PYTHON, "id": "again"}])):
            with self.subTest(last=last), patch("app.agent.tools.bash.LIMITS", budget(1)):
                self.requests.clear()
                self.runner.run.reset_mock()
                self.replies[:] = [response("Checking.", tool_calls=[PYTHON]),
                                   response(tool_calls=[{**PYTHON, "id": "extra"}]), last]
                stream = self.client.post(self.chat() + "/messages", json={"text": "Calculate."})
                self.assertEqual(json.loads(stream.text.splitlines()[-1])["type"], "error")
                self.assertEqual(len(self.requests), 3)
                self.runner.run.assert_awaited_once()

    def test_unsuccessful_finish_on_closure_does_not_retry(self):
        for reason in ("length", "cancelled", "content_filter"):
            with self.subTest(reason=reason), patch("app.agent.tools.bash.LIMITS", budget(1)):
                self.requests.clear()
                self.replies.extend([response(tool_calls=[PYTHON]), response(reasoning_text="Wait.", finish_reason=reason)])
                stream = self.client.post(self.chat() + "/messages", json={"text": "Calculate."})
                self.assertEqual(json.loads(stream.text.splitlines()[-1])["type"], "error")
                if reason == "length":
                    self.assertIn("used its output limit", stream.text)
                self.assertEqual(len(self.requests), 2)

    def test_consecutive_refusals_close_unused_search_without_running_more_code(self):
        chat = self.chat()
        search = app.state.web_search = WebSearch(None)
        search.search = AsyncMock()
        self.replies.extend(response(tool_calls=[{**PYTHON, "id": str(i)}]) for i in range(3))
        with patch("app.agent.tools.bash.LIMITS", budget(1)):
            self.ask(chat, "Calculate.", "Done.")
        self.assertEqual([r.get("tool_choice") for r in self.requests], [None, None, None, "none"])
        self.runner.run.assert_awaited_once()
        search.search.assert_not_awaited()

    def test_oversize_programs_return_errors_and_allow_a_retry_within_the_shared_budget(self):
        chat = self.chat()
        retry = "# " + "é" * 10_239
        self.replies.extend([
            response(tool_calls=[call("p", "bash", command=retry + "x")]),
            response(tool_calls=[call("b", "bash", command="x" * 20_481)]),
            response(tool_calls=[call("retry", "bash", command=retry)]),
        ])
        with patch("app.agent.tools.bash.LIMITS", budget(3)):
            messages = self.ask(chat, "Calculate.", "Done.")
        self.runner.run.assert_awaited_once()
        self.assertEqual(self.runner.run.await_args.kwargs["code"], retry)
        results = [m for m in messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], ["p", "b", "retry"])
        bodies = [json.loads(m["content"]) for m in results]
        self.assertEqual([r["code_calls_remaining"] for r in bodies], [2, 1, 0])
        self.assertEqual(bodies[0]["error"], "Bash code is 20481 UTF-8 bytes. Limit it to 16384 bytes per call.")
        self.assertEqual(bodies[1]["error"], "Bash code is 20481 UTF-8 bytes. Limit it to 16384 bytes per call.")
        self.assertEqual(bodies[2]["stdout"], "2\n")
        self.assertNotIn("tool_choice", self.requests[-2])
        self.assertEqual(self.requests[-1]["tool_choice"], "none")
        saved = self.client.get(chat).json()["turns"][-1]
        self.assertEqual([row["status"] for row in saved["tool_activity"]], ["failed", "failed", "completed"])

    @patch("app.agent.tool_loop.HISTORY_TOOLS", False)
    def test_multiple_rounds_replay_exact_pairs_without_reasoning_and_respect_mode_changes(self):
        chat = self.chat()
        self.runner.run.side_effect = [
            ProgramResult("private", exit_code=7),
            ProgramResult("", "ValueError: private detail\n", 1),
            ProgramResult("", exit_code=None, stop_reason="cancelled"),
        ]
        self.assertEqual(self.client.put(f"{chat}/model", json={"model": "remote"}).status_code, 204)
        second = {**PYTHON, "id": "p2"}
        self.replies.extend([
            response("Checking.\n\nOne.", tool_calls=[BASH, PYTHON], reasoning_text="internal thoughts"),
            response("Retrying.", tool_calls=[second]),
        ])
        self.set_settings(chat, "full")
        active = self.ask(chat, "Check.", "Done.")
        self.assertEqual(active[2]["reasoning_content"], "internal thoughts")
        self.assertIn("private detail", active[4]["content"])
        exchanges = [{k: v for k, v in msg.items() if k != "reasoning_content"} for msg in active[2:]]
        for message in exchanges:
            if message["role"] == "tool":
                body = json.loads(message["content"])
                del body["code_calls_remaining"]
                message["content"] = json.dumps(body)
        self.assertEqual([msg["content"] for msg in exchanges if msg["role"] == "assistant"],
                         ["Checking.\n\nOne.", "Retrying."])
        with self.store._connect() as db:
            record = json.loads(db.execute("SELECT record FROM turns").fetchone()[0])
        self.assertEqual(record["rounds"][0]["reasoning"]["head"], "internal thoughts")
        self.assertNotIn("internal thoughts", repr(record["messages"]))
        for mode in ("placeholder", "none", "minimal", "full"):
            app.state.conversations.clear()
            self.set_settings(chat, mode)
            history = self.ask(chat, "Next.", "OK")
            if mode in ("none", "minimal"):
                prefix = ("[Tools used: bash (exit 7), bash (exit 1), bash (cancelled)]\n\n"
                          if mode == "minimal" else "")
                self.assertEqual(history[1], {"role": "assistant",
                                              "content": prefix + "Checking.\n\nOne.\n\nRetrying.\n\nDone."})
            else:
                expected = [dict(msg) for msg in exchanges]
                if mode == "placeholder":
                    for index, status in ((1, "exit 7"), (2, "exit 1"), (4, "cancelled")):
                        expected[index]["content"] = f"[Tool {status}. Result omitted.]"
                self.assertEqual(history[1:6], expected)
                self.assertEqual(history[6], {"role": "assistant", "content": "Done."})

    def test_none_full_none_reuses_the_original_exchange_after_restart_and_model_change(self):
        chat = self.chat()
        self.set_settings(chat, "none")
        self.replies.append(response("Working.", tool_calls=[PYTHON]))
        pair = self.ask(chat, "First.", "Done.")[2:]
        pair[1] = {**pair[1], "content": json.dumps({"stdout": "2\n", "stderr": "", "exit_code": 0})}
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        self.set_settings(chat, "full")
        self.assertEqual(self.client.put(f"{chat}/model", json={"model": "remote"}).status_code, 204)
        self.assertEqual(self.ask(chat, "Why?", "OK")[:-2], [
            {"role": "user", "content": "First."}, *pair, {"role": "assistant", "content": "Done."},
        ])
        self.set_settings(chat, "none")
        self.assertEqual(self.ask(chat, "Again.", "OK")[:-2], [
            {"role": "user", "content": "First."}, {"role": "assistant", "content": "Working.\n\nDone."},
            {"role": "user", "content": "Why?"}, {"role": "assistant", "content": "OK"},
        ])

    def test_source_numbers_continue_across_restore_but_each_reply_lists_only_its_sources(self):
        search = app.state.web_search = WebSearch(None)
        for mode in ("none", "minimal", "placeholder", "full"):
            with self.subTest(mode=mode), patch(MODE, mode):
                chat = self.chat()
                for number in (1, 2, 3):
                    if number == 3:
                        app.state.conversations.clear()
                        app.state.chat_store = ChatStore(self.store.path)
                    url = f"https://example.test/{number}"
                    search.search = AsyncMock(return_value=[SearchResult("News", url, "Excerpt")])
                    self.replies.append(response(tool_calls=[{**SEARCH, "id": f"s{number}"}]))
                    active = self.ask(chat, "Search.", f"News [{number}]")
                    [hit] = json.loads(active[-1]["content"])["results"]
                    self.assertEqual((hit["number"], hit["url"]), (number, url))
                    saved = self.client.get(chat).json()["turns"][-1]
                    self.assertEqual(saved["tool_activity"][-1]["sources"],
                                     [{"number": number, "title": "News", "url": url}])
                self.ask(chat, "Follow up.", "Copied [1], array[1].")
                saved = self.client.get(chat).json()["turns"][-1]
                self.assertEqual(saved["tool_activity"], [])
                self.assertEqual(saved["assistant"], "Copied [1], array[1].")

    def test_reused_search_id_cannot_recover_sources_from_an_earlier_round(self):
        chat = self.chat()
        search = app.state.web_search = WebSearch(None)
        search.search = AsyncMock(return_value=[SearchResult("News", "https://example.test/", "Hidden summary")])
        self.replies.extend([response(tool_calls=[SEARCH]), response(tool_calls=[SEARCH])])
        self.client.post(f"{chat}/messages", json={"text": "Question"})
        app.state.conversations.clear()
        [turn] = self.client.get(chat).json()["turns"]
        first, repeated = turn["tool_activity"]
        self.assertEqual(first["sources"][0]["number"], 1)
        self.assertEqual(repeated, {"type": "tool_call", "round": 2, "id": "s", "name": "web_search",
                                    "status": "interrupted"})
        self.assertNotIn("Hidden summary", repr(turn))
        search.search.assert_awaited_once()

    @patch(MODE, "full")
    def test_interrupted_search_preserves_its_results_and_reserves_source_numbers(self):
        chat = self.chat()
        search = app.state.web_search = WebSearch(None)
        search.search = AsyncMock(side_effect=[
            [SearchResult("Old", "https://old.test/", "First excerpt")],
            [SearchResult("New", "https://new.test/", "Second excerpt")],
        ])
        self.replies.extend([response(tool_calls=[SEARCH]), 'event: response.failed\ndata: {}\n'])
        self.client.post(f"{chat}/messages", json={"text": "First question"})
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        self.replies.append(response(tool_calls=[SEARCH]))
        active = self.ask(chat, "Another question", "Result [2].")
        self.assertEqual(active[0]["content"], "First question")
        self.assertEqual(json.loads(active[2]["content"])["results"][0]["summary"], "First excerpt")
        self.assertEqual(active[3]["content"], history_prompts.INTERRUPTED_MARKER)
        self.assertEqual(json.loads(active[-1]["content"])["results"][0]["number"], 2)
        prior, current = self.client.get(chat).json()["turns"]
        self.assertEqual(prior["status"], "interrupted")
        self.assertEqual(prior["tool_activity"][-1]["sources"][0]["number"], 1)
        self.assertEqual(current["tool_activity"][-1]["sources"][0]["number"], 2)

    def test_number_only_answer_live_restored_and_after_switching_models(self):
        self.runner.run.return_value = ProgramResult("1000\n")
        chat = self.chat()
        self.set_settings(chat, "none")
        self.replies.append(response(tool_calls=[PYTHON]))
        self.ask(chat, "100 × 10?", "1000")
        self.assertEqual(self.ask(chat, "Explain.", "Multiplication.")[1]["content"], "1000")
        expected = [
            {"role": "user", "content": "100 × 10?"},
            {"role": "assistant", "content": "[Tools used: bash (succeeded)]\n\n1000"},
            {"role": "user", "content": "Explain."},
            {"role": "assistant", "content": "Multiplication."},
        ]
        for model in ("remote", "local"):
            self.set_settings(chat, "minimal")
            self.assertEqual(self.client.put(f"{chat}/model", json={"model": model}).status_code, 204)
            self.assertEqual(self.ask(chat, "Again.", "OK")[:-2], expected)
            self.assertEqual(self.requests[-1]["allow_remote"], model == "remote")
            expected.extend([{"role": "user", "content": "Again."}, {"role": "assistant", "content": "OK"}])
            app.state.conversations.clear()
        self.set_settings(chat, "none")
        self.assertEqual(self.ask(chat, "Why?", "OK")[1], {"role": "assistant", "content": "1000"})
        turn = self.client.get(chat).json()["turns"][0]
        self.assertNotIn("tool_outcomes", turn)
        self.assertEqual(turn["assistant"], "1000")

    @patch(MODE, "minimal")
    def test_mixed_batches_keep_full_loop_and_only_ordered_outcomes_on_follow_up(self):
        chat = self.chat()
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
            {"error": "A previous job was cancelled.", "code_calls_remaining": 6},
            {"error": "Service stopped.", "search_calls_remaining": 3},
            {"stdout": "private", "stderr": "", "exit_code": 7, "code_calls_remaining": 6},
            {"stdout": "secret", "stderr": "", "exit_code": 0, "code_calls_remaining": 4},
            {"error": "Bash was cancelled.", "files": "discarded: cancelled", "code_calls_remaining": 4},
        ])
        self.assertNotIn("[Tools used:", json.dumps(active))
        with self.store._connect() as db:
            rounds = json.loads(db.execute("SELECT record FROM turns").fetchone()[0])["rounds"]
        outcomes = [tool for step in rounds for tool in step.get("tools", ())]
        self.assertEqual([o["call_id"] for o in outcomes], ["p", "s", "b", "p2", "b2"])
        self.assertEqual([len(step.get("tools", ())) for step in rounds], [3, 2, 0])
        self.assertEqual([(o["name"], o["outcome"]) for o in outcomes], [
                ("bash", "failed"), ("web_search", "cancelled"), ("bash", "exit 7"),
                ("bash", "succeeded"), ("bash", "cancelled"),
        ])
        for restore in (False, True):
            if restore:
                app.state.conversations.clear()
            self.assertEqual(self.ask(chat, "Explain.", "OK")[:2], [
                {"role": "user", "content": "Check."},
                {"role": "assistant", "content": (
                    "[Tools used: bash (failed), web_search (cancelled), bash (exit 7), "
                    "bash (succeeded), bash (cancelled)]\n\nChecking.\n\nRetrying.\n\nDone."
                )},
            ])

    def test_unexpected_first_tool_failure_survives_reopen_and_allows_recovery(self):
        chat = self.chat()
        self.set_settings(chat, "full")
        self.runner.run.side_effect = [KeyError("private-key"), ProgramResult("42")]
        self.replies.extend([response(tool_calls=[BASH]), response(tool_calls=[PYTHON]), response("42")])
        with self.assertLogs("app.agent.tool_batch", "ERROR") as log:
            stream = self.client.post(chat + "/messages", json={"text": "Calculate."})
        events = [json.loads(line) for line in stream.text.splitlines()]
        self.assertEqual(events[-1]["type"], "done")
        failed, = [e for e in events if e.get("status") == "failed"]
        result = json.loads(self.requests[1]["messages"][-1]["content"])
        self.assertEqual(result["error"], failed["error"])
        self.assertEqual(result["code_calls_remaining"], config.LIMITS.code_calls_per_reply - 1)
        self.assertIn("KeyError", log.output[0])
        self.assertIn("bash.py", log.output[0])
        app.state.conversations.clear()
        turn, = self.client.get(chat).json()["turns"]
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(turn["tool_activity"][0], failed)
        history = self.ask(chat, "Next.", "OK")
        self.assertEqual(history[0], {"role": "user", "content": "Calculate."})
        self.assertEqual([m["tool_call_id"] for m in history if m["role"] == "tool"], ["b", "p"])
        self.assertNotIn("private-key", str((stream.text, turn, self.requests, log.output)))

    def test_unexpected_error_preparing_voice_search(self):
        chat = self.chat()
        app.state.web_search = WebSearch(None)
        self.offer_calls(SEARCH)
        with patch.object(WebSearch, "prepare", side_effect=KeyError("internal")), \
                self.assertLogs("app.agent.tool_batch"):
            done, = self.voice_replies(chat)
        self.assertEqual(done["type"], "done")
        self.assertIn("error", json.loads(self.requests[-1]["messages"][-1]["content"]))
        turn, = self.client.get(chat).json()["turns"]
        self.assertEqual(turn["tool_activity"][0]["status"], "failed")

    def test_tool_failure_after_publishing_keeps_file_and_other_batch_results(self):
        chat = self.chat()
        self.runner.run.side_effect = [ProgramResult("ok"), ProgramResult("", output=(Entry("output/x", b"42", 1),))]
        self.replies.append(response(tool_calls=[PYTHON, BASH]))
        with patch("app.agent.tools.bash.Bash.finish", side_effect=[
                Completed({"stdout": "ok"}), KeyError("internal")]), self.assertLogs("app.agent.tool_batch"):
            messages = self.ask(chat, "Save.", "Done.")
        first, second = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        self.assertEqual(first["stdout"], "ok")
        self.assertIn("error", second)
        self.assertEqual(second["files"], "changed")
        self.assertEqual(self.client.get(chat + "/output/x").content, b"42")
        turn, = self.client.get(chat).json()["turns"]
        self.assertEqual(turn["files"], "changed")
        self.assertEqual([r["status"] for r in turn["tool_activity"]], ["completed", "failed"])

    @patch(MODE, "minimal")
    def test_output_limit_stop_differs_from_truncated_success(self):
        chat = self.chat()
        self.runner.run.side_effect = [
            ProgramResult("partial", exit_code=None, stop_reason="output_limit"),
            ProgramResult("partial", stdout_truncated=True),
        ]
        self.replies.append(response(tool_calls=[PYTHON, {**PYTHON, "id": "p2"}]))
        self.ask(chat, "Try.", "OK")
        rows = self.client.get(chat).json()["turns"][0]["tool_activity"]
        self.assertEqual([(r["status"], r["truncated"], r["stopped"]) for r in rows],
                         [("failed", True, True), ("completed", True, False)])
        self.assertEqual(self.ask(chat, "Explain.", "OK")[1]["content"],
                         "[Tools used: bash (failed), bash (succeeded)]\n\nOK")

    @patch(MODE, "minimal")
    def test_preparation_failure_and_rejected_names_preserve_order_without_inserting_model_text(self):
        chat = self.chat()
        search = app.state.web_search = WebSearch(None)
        search.prepare = Mock(side_effect=ToolError("Unavailable"))
        self.replies.extend([response(tool_calls=[PYTHON, SEARCH]),
                             response(tool_calls=[call("bad", "x]\n\nprivate")])])
        self.ask(chat, "Try.", "OK")
        self.assertEqual(self.ask(chat, "Explain.", "OK")[1]["content"],
                         "[Tools used: bash (succeeded), web_search (failed), unknown_tool (failed)]\n\nOK")


class InterruptedHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch(MODE, "minimal"))
        self.store = ChatStore(Path(self.enterContext(TemporaryDirectory())) / "chats.db")
        self.owner, _ = self.store.create_chat(None, "chat", "local")
        self.chat = Conversation(save_turn=lambda turn: self.store.save_turn(self.owner, "chat", turn))
        self.runner = SimpleNamespace(available=True, run=AsyncMock(side_effect=[
            ProgramResult("private"), ProgramResult("", exit_code=None, stop_reason="cancelled"),
        ]))

    async def check_history(self, text):
        restored = Conversation(self.store.turns(self.owner, "chat"))
        for chat in (self.chat, restored):
            async def stream_reply(messages, **kwargs):
                self.assertEqual(messages[:-2], [
                    {"role": "user", "content": "Start."}, {"role": "assistant", "content": text},
                ])
                yield "OK"

            events = [event async for event in chat.reply(SimpleNamespace(stream_reply=stream_reply), "Next.")]
            self.assertEqual(events[-1]["type"], "done")
            self.assertEqual(events[-1].get("turn_id"), chat.turns[-1].id)

    async def test_stop_between_model_and_tool_preserves_request_without_inventing_a_result(self):
        async def stream_reply(*args, **kwargs):
            yield "Checking."
            yield [PYTHON]

        handlers = select_reply_tools(None, owner=self.owner, runner=self.runner)
        events = self.chat.reply(SimpleNamespace(stream_reply=stream_reply), "Start.", handlers=handlers)
        async for event in events:
            if event.get("text") == "\n\n":
                await events.aclose()
                break
        self.runner.run.assert_not_awaited()
        [turn] = self.store.turns(self.owner, "chat")
        self.assertEqual(turn.messages[-1]["tool_calls"], [PYTHON])
        self.assertEqual(turn.tool_activity[0]["status"], "interrupted")
        for mode in ("full", "placeholder", "minimal", "none"):
            self.assertEqual(turn_history(turn, mode)[1:], [
                {"role": "assistant", "content": "Checking.\n\n[Reply interrupted]"},
            ])

    async def test_repeated_id_cannot_claim_a_previous_round_result_on_stop(self):
        async def stream_reply(messages, **kwargs):
            if messages[-1]["role"] == "tool":
                yield "Checking again."
            yield [PYTHON]

        handlers = select_reply_tools(None, owner=self.owner, runner=self.runner)
        events = self.chat.reply(SimpleNamespace(stream_reply=stream_reply), "Start.", handlers=handlers)
        async for event in events:
            if event.get("text") == "\n\n":
                await events.aclose()
                break
        self.runner.run.assert_awaited_once()
        [turn] = self.store.turns(self.owner, "chat")
        self.assertEqual(turn.status, "interrupted")
        for mode in ("full", "auto", "placeholder"):
            history = turn_history(turn, mode)
            self.assertEqual([m["role"] for m in history], ["user", "assistant", "tool", "assistant"])
            self.assertEqual(history[-1]["content"], "Checking again.\n\n[Reply interrupted]")

    async def test_stop_with_later_results_and_first_call_still_waiting(self):
        with patch(MODE, "full"):
            await self.stop_mixed_batch()
        stored = self.store.turns(self.owner, "chat")
        for turns in (self.chat.turns, stored):
            for mode in ("full", "placeholder"):
                history = model_history(turns, mode)
                self.assertEqual(history[1], {"role": "assistant", "content": "", "tool_calls": [PYTHON, BASH]})
                self.assertEqual([msg["tool_call_id"] for msg in history[2:4]], ["p", "b"])
                self.assertEqual([msg["content"] for msg in history[2:4]], (
                    ['{"stdout": "private", "stderr": "", "exit_code": 0}', '{"error": "Bash was cancelled."}'] if mode == "full" else
                    ["[Tool succeeded. Result omitted.]", "[Tool cancelled. Result omitted.]"]
                ))
                self.assertEqual(history[4:], [{"role": "assistant", "content": "[Reply interrupted]"}])
        await self.check_history("[Tools used: bash (succeeded), bash (cancelled)]\n\n[Reply interrupted]")

    async def test_stop_survives_timeout_in_an_already_finished_call(self):
        with patch("app.agent.tools.bash.Bash.finish", side_effect=[
                Completed({"stdout": "private"}), TimeoutError("internal")]), self.assertLogs("app.agent.tool_batch"):
            await self.stop_mixed_batch(last_status="failed")

    async def stop_mixed_batch(self, last_status="cancelled"):
        async def stream_reply(*args, **kwargs):
            yield [SEARCH, PYTHON, BASH]

        search = WebSearch(None)
        started = asyncio.Event()

        async def wait_for_search(_):
            started.set()
            await asyncio.Event().wait()

        search.search = wait_for_search
        handlers = select_reply_tools(search, owner=self.owner, runner=self.runner)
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
        self.assertEqual(turn.status, "interrupted")
        self.assertEqual(turn.assistant, "")
        self.assertEqual(turn.messages[1]["tool_calls"], [SEARCH, PYTHON, BASH])
        self.assertNotIn("outcome", turn.rounds[0]["tools"][0])
        self.assertIn("run_ms", turn.rounds[0]["tools"][0])
        self.assertEqual([row["status"] for row in turn.tool_activity], ["interrupted", "completed", last_status])
        if last_status == "cancelled":
            self.assertEqual(turn.tool_activity[-1]["error"], "Bash was cancelled.")
        self.assertEqual([m["tool_call_id"] for m in turn.messages[2:]], ["p", "b"])
        self.assertEqual(model_history(self.chat.turns, "none")[1]["content"], history_prompts.INTERRUPTED_MARKER)

    async def test_temporary_limit_during_stop_preserves_cancellation_and_generator_close(self):
        async def stream_reply(*args, **kwargs):
            yield [SEARCH, PYTHON]

        async def slow_search(_):
            await asyncio.Event().wait()

        search = WebSearch(None)
        search.search = slow_search
        # Leave space for the late result at most, without enough room for the full record.
        result_bytes = len(json.dumps({"stdout": "1000", "stderr": "", "exit_code": 0}))
        for remaining in (0, result_bytes - 1, result_bytes):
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
                    self.assertFalse(session.chat.active or session.chat.turns)
                    outcome = session.outcome("r")
                    self.assertEqual((outcome["state"], outcome["turns"]), ("unsaved", []))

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
        self.chat.playback.segments.extend([(2, "Spoken."), (2, "Unplayed.")])
        self.chat.mark_played("voice", played)
        self.chat.finish_playback("voice", interrupted=True)

    async def test_voice_stop_before_playback_keeps_completed_calls(self):
        await self.stop_voice(0)
        await self.check_history("[Tools used: bash (succeeded)]\n\n[Reply interrupted]")

    async def test_voice_stop_commits_only_played_text_and_completed_calls(self):
        await self.stop_voice(1)
        await self.check_history("[Tools used: bash (succeeded)]\n\nSpoken.\n\n[Reply interrupted]")

    @patch(MODE, "full")
    async def test_voice_rounds_use_confirmed_speech_instead_of_generated_text(self):
        async def stream_reply(messages, **kwargs):
            if messages[-1]["role"] == "user":
                yield "**Checking.** Unplayed."
                yield [PYTHON]
            else:
                yield "Unplayed answer."

        handlers = select_reply_tools(None, owner=self.owner, runner=self.runner)
        async for _ in self.chat.reply(SimpleNamespace(stream_reply=stream_reply), "Start.",
                                       spoken=True, response_id="voice", handlers=handlers):
            pass
        self.chat.playback.segments.extend([(1, "Checking."), (1, "Unplayed."), (2, "Unplayed answer.")])
        self.chat.mark_played("voice", 1)
        self.chat.finish_playback("voice", interrupted=True)
        stored = self.store.turns(self.owner, "chat")
        self.assertNotIn("Unplayed", repr(stored))
        for turns in (self.chat.turns, stored):
            self.assertEqual(model_history(turns, "full")[1:], [
                {"role": "assistant", "content": "Checking.", "tool_calls": [PYTHON]},
                {"role": "tool", "tool_call_id": "p", "content": '{"stdout": "private", "stderr": "", "exit_code": 0}'},
                {"role": "assistant", "content": "[Reply interrupted]"},
            ])

    async def test_timeout_after_a_completed_call_keeps_the_exchange_for_continuation(self):
        async def stream_reply(messages, **kwargs):
            if messages[-1]["role"] == "user":
                yield [PYTHON]
            else:
                raise TimeoutError

        handlers = select_reply_tools(None, owner=self.owner, runner=self.runner)
        events = [e async for e in self.chat.reply(SimpleNamespace(stream_reply=stream_reply), "Start.", handlers=handlers)]
        self.assertEqual(events[-1]["type"], "error")
        [turn] = self.store.turns(self.owner, "chat")
        self.assertEqual((turn.status, turn.error_code), ("interrupted", "timeout"))
        self.assertEqual(events[-1]["turn_status"], "interrupted")
        self.assertEqual(turn.id, events[-1]["turn_id"])
        self.assertEqual(turn.tool_outcomes[0]["outcome"], "succeeded")
        for mode in ("none", "minimal", "placeholder", "full"):
            history = model_history([turn], mode)
            self.assertEqual(history[0]["content"], "Start.")
            self.assertTrue(history[-1]["content"].endswith(history_prompts.INTERRUPTED_MARKER))
            self.assertEqual(len(history), 4 if mode in ("full", "placeholder") else 2)
