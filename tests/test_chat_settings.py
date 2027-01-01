import asyncio
import json
from unittest.mock import patch
from uuid import UUID, uuid4

from app.agent.prompts import history as prompts
from app.api.access import GUEST_COOKIE
from app.chats.store import ChatStore
from app.chats.turns import ChatTurn
from app.config import LIMITS
from app.main import app
from app.upstreams.llm.client import PoolError
from app.upstreams.sandbox.client import ProgramResult
from test_chat_tools import ChatFixture, PUBLIC
from test_tool_history import MODE, PYTHON


ON = {"tool_history_mode": "none", "transcript_access": True}
OFF = {"tool_history_mode": "minimal", "transcript_access": False}


class ChatSettingsTests(ChatFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch(MODE, "none"))
        self.enterContext(patch("app.api.models.SANDBOX_CHAT_JSON", True))
        self.enterContext(patch("app.agent.tool_loop.SANDBOX_CHAT_JSON", True))

    def ask(self, chat):
        self.offer_calls(PYTHON)
        stream = self.client.post(chat + "/messages", json={"text": "Calculate."})
        self.assertIn('"type": "done"', stream.text)
        return self.requests[-2]["messages"][:-2]

    def test_title_from_the_first_complete_reply_only_in_text_and_voice(self):
        pool = app.state.llm_pool
        for voice in (False, True):
            chat = self.chat()
            with patch.object(pool, "loaded_local_model", return_value={"name": "local"}), \
                    patch.object(pool, "local_output", return_value="  A short title  ") as suggest:
                if voice:
                    self.offer_calls(PYTHON)
                    self.assertEqual(list(self.voice_replies(chat))[-1]["type"], "done")
                else:
                    self.ask(chat)
                self.assertEqual(self.client.get(chat).json()["title"], "A short title")
                app.state.conversations.clear()
                self.ask(chat)
                suggest.assert_awaited_once()
                self.assertEqual(json.loads(suggest.await_args.args[1]), {"user": "Calculate.", "assistant": "Result."})
                self.assertEqual(self.client.get("/api/conversations").json()[0]["title"], "A short title")

    def test_missing_model_or_failed_generation_keeps_initial_title_without_retries(self):
        pool = app.state.llm_pool
        for result in (None, TimeoutError(), PoolError("busy"), "a\nb", "x" * 81, " "):
            chat = self.chat()
            with patch.object(pool, "loaded_local_model", return_value=result is not None) as loaded, \
                    patch.object(pool, "local_output", side_effect=[result]) as suggest:
                self.ask(chat)
                self.ask(chat)
                loaded.assert_awaited_once()
                self.assertEqual(suggest.await_count, int(result is not None))
                self.assertEqual(self.client.get(chat).json()["title"], "Calculate.")

    def test_rename_or_deletion_beats_a_pending_title(self):
        async def exercise(chat, rename):
            chat_id = chat.rsplit("/", 1)[1]
            owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
            live = app.state.conversations[UUID(chat_id)]
            messages = [{"role": "user", "content": "Question"}, {"role": "assistant", "content": "Answer"}]
            for status in ("failed", "interrupted"):
                live._commit(ChatTurn(messages, "other", status=status))
                self.assertIsNone(live.title_task)
            gate = asyncio.Event()

            async def delay(*args):
                await gate.wait()
                return "Late suggestion"

            with patch.object(app.state.llm_pool, "loaded_local_model", return_value=True), \
                    patch.object(app.state.llm_pool, "local_output", side_effect=delay):
                live._commit(ChatTurn(messages, "other"))
                await asyncio.sleep(0)
                if rename:
                    self.assertTrue(self.store.set_title(owner, chat_id, "Question"))
                else:
                    self.store.delete_last_turn(owner, chat_id, live.turns[-1].id)
                gate.set()
                await live.title_task
                self.assertEqual(self.store.get_chat(owner, chat_id)["title"], "Question")
                live._commit(ChatTurn(messages, "other"))
                if rename:
                    self.assertIsNone(live.title_task)
                else:
                    await live.title_task
                    self.assertEqual(self.store.get_chat(owner, chat_id)["title"], "Late suggestion")

        for rename in (True, False):
            asyncio.run(exercise(self.chat(), rename))

    def test_defaults_are_copied_once_even_while_blocked(self):
        with patch("app.api.models.SANDBOX_CHAT_JSON", False), patch("app.agent.tool_loop.SANDBOX_CHAT_JSON", False):
            models = self.client.get("/api/models").json()
            self.assertEqual(models["chat_defaults"], ON)
            self.assertEqual(models["transcript_blocked"], "server")
            a = self.chat()
            self.ask(a)
            self.assertIsNone(self.runner.run.await_args.kwargs["chat_json"])
            created = self.client.post("/api/conversations", json={"model": "local", "settings": OFF}).json()
            self.assertEqual(created["settings"], OFF)
            b = "/api/conversations/" + created["id"]
            self.set_settings(a, "placeholder")
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        with patch(MODE, "placeholder"):
            self.assertIsNone(self.client.get("/api/models").json()["transcript_blocked"])
            for chat, expected in ((a, {**ON, "tool_history_mode": "placeholder"}), (b, OFF)):
                self.assertEqual(self.client.put(chat + "/model", json={"model": "remote"}).status_code, 204)
                self.assertEqual(self.client.get(chat).json()["settings"], expected)
                self.ask(chat)
                self.assertEqual(self.runner.run.await_args.kwargs["chat_json"] is not None, chat == a)

    def test_rename_keeps_recency_and_survives_reopen_and_later_messages(self):
        chat = self.chat()
        self.ask(chat)
        before = self.client.get(chat).json()
        title = "TI-57 & geheugen"
        self.assertEqual(self.client.put(chat + "/title", json={"title": f"  {title} "}).status_code, 204)
        self.assertEqual(self.client.get("/api/conversations").json(), [
            {"id": before["id"], "title": title, "updated_at": before["updated_at"]},
        ])
        app.state.conversations.clear()
        app.state.chat_store = ChatStore(self.store.path)
        self.assertEqual(self.client.get(chat).json(), {**before, "title": title})
        self.ask(chat)
        self.assertEqual(self.client.get(chat).json()["title"], title)
        self.assertNotIn(title, str(self.requests))

    def test_rename_validates_title_origin_and_owner(self):
        chat = self.chat()
        path = chat + "/title"
        for title in ("", "   ", "a\nb", "a\0b", "x" * (LIMITS.chat_title_chars + 1), None):
            self.assertEqual(self.client.put(path, json={"title": title}).status_code, 422)
        _, other = self.store.create_chat(None, str(uuid4()), "local")
        for headers, status in (({"Cookie": GUEST_COOKIE + "=" + other}, 404),
                                ({"Origin": PUBLIC}, 403), ({"X-Temporary-Key": "x"}, 403)):
            self.assertEqual(self.client.put(path, json={"title": "Changed"}, headers=headers).status_code, status)
        self.assertIsNone(self.client.get(chat).json()["title"])

    def test_public_preference_is_independent_of_permission(self):
        self.client.headers.update({"Host": PUBLIC.split("//")[1], "Origin": PUBLIC, "X-Forwarded-Proto": "https"})
        app.state.public_files = False
        self.assertEqual(self.client.get("/api/models").json()["transcript_blocked"], "profile")
        chat = self.chat()
        self.assertEqual(self.client.get(chat + "/settings").json(), ON)
        self.set_settings(chat, "minimal", False)
        app.state.public_files = True
        self.assertIsNone(self.client.get("/api/models").json()["transcript_blocked"])
        self.assertEqual(self.client.get(chat + "/settings").json(), OFF)
        self.ask(chat)
        self.assertIsNone(self.runner.run.await_args.kwargs["chat_json"])

    def test_settings_validate_the_whole_pair_and_never_renew_or_load_history(self):
        chat = self.chat()
        path = chat + "/settings"
        app.state.conversations.clear()
        with self.store._connect() as db:
            db.execute("UPDATE guests SET expires_at = 2147483647")
        for bad in ({}, {"tool_history_mode": "none"}, {"transcript_access": True},
                    {**ON, "tool_history_mode": "bad"}, {**OFF, "model": "local"},
                    *({**OFF, "transcript_access": v} for v in (None, 0, 1, "false"))):
            self.assertEqual(self.client.post("/api/conversations", json={"settings": bad}).status_code, 422)
            self.assertEqual(self.client.put(path, json=bad).status_code, 422)
        for headers in ({"Origin": PUBLIC}, {"X-Temporary-Key": "x"}):
            self.assertEqual(self.client.put(path, headers=headers, json=OFF).status_code, 403)
        with patch.object(self.store, "turns", side_effect=AssertionError):
            result = self.client.get(path)
            self.assertEqual(result.json(), ON)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.set_settings(chat, "minimal", False)
        self.assertFalse(app.state.conversations)
        with self.store._connect() as db:
            self.assertEqual(db.execute("SELECT expires_at FROM guests").fetchone()[0], 2147483647)
        _, other = self.store.create_chat(None, str(uuid4()), "local")
        for headers in ({"Cookie": GUEST_COOKIE + "=" + other}, {}):
            if not headers:
                with self.store._connect() as db:
                    db.execute("UPDATE guests SET expires_at = 0")
            self.assertEqual(self.client.get(path, headers=headers).status_code, 404)
            self.assertEqual(self.client.put(path, headers=headers, json=ON).status_code, 404)

    def test_all_ten_requests_from_the_same_first_turn(self):
        chat = self.chat()
        self.set_settings(chat, "none", False)
        self.ask(chat)
        live = self.requests[-1]["messages"][2:]
        original = [live[0], {**live[1], "content": json.dumps({"stdout": "2\n", "stderr": "", "exit_code": 0})}]
        first = self.client.get(chat).json()["turns"][0]
        for mode in ("none", "minimal", "placeholder", "full", "auto"):
            for access in (False, True):
                with self.subTest(mode=mode, access=access):
                    self.set_settings(chat, mode, access)
                    history = self.ask(chat)
                    if mode == "minimal":
                        self.assertEqual(history[1]["content"], "[Tools used: bash (succeeded)]\n\nResult.")
                    elif mode == "none":
                        self.assertEqual(len(history), 2)
                        self.assertEqual(history[1]["content"], "Result.")
                    else:
                        self.assertEqual(history[1], original[0])
                        expected = original[1]["content"]
                        if mode == "placeholder":
                            address = " Available in /chat.json at turns[0].messages[2].content" if access else ""
                            expected = f"[Tool succeeded. Result omitted.{address}]"
                        self.assertEqual(history[2]["content"], expected)
                    if access and mode != "placeholder":
                        self.assertEqual(history, without_access)
                    else:
                        without_access = history
                    available = access and mode not in ("full", "auto")
                    for request in self.requests[-2:]:
                        self.assertEqual(prompts.CHAT_JSON_INSTRUCTIONS in request["instructions"], available)
                    self.assertEqual(self.requests[-1]["messages"][-2:], live)
                    data = self.runner.run.await_args.kwargs["chat_json"]
                    if available:
                        saved, current = json.loads(data)["turns"]
                        self.assertEqual(saved["messages"][1:3], original)
                        self.assertEqual(saved["mode"], "none")
                        self.assertEqual(current["mode"], mode)
                    else:
                        self.assertIsNone(data)
                    app.state.conversations.clear()
                    with self.store._connect() as db:
                        db.execute("DELETE FROM turns WHERE id != ?", (first["id"],))

    def test_change_during_tool_execution_applies_only_to_next_text_or_voice_turn(self):
        for voice in (False, True):
            with self.subTest(voice=voice):
                chat = self.chat()
                self.set_settings(chat, "none", False)
                self.runner.run.reset_mock()

                def change(*args, **kwargs):
                    self.set_settings(chat, "placeholder")
                    return ProgramResult("2\n")

                self.runner.run.side_effect = change
                if voice:
                    self.offer_calls(PYTHON)
                    self.offer_calls(PYTHON)
                    self.assertEqual([e["type"] for e in self.voice_replies(chat, turns=2)], ["done", "done"])
                else:
                    self.ask(chat)
                    self.ask(chat)
                first, second = self.runner.run.await_args_list
                self.assertIsNone(first.kwargs["chat_json"])
                self.assertIsNotNone(second.kwargs["chat_json"])
                previous, current = json.loads(second.kwargs["chat_json"])["turns"]
                self.assertFalse(previous["transcript_access"])
                self.assertEqual([r["transcript"] for r in previous["rounds"]], [{"state": "off"}] * 2)
                self.assertEqual(previous["messages"][2]["role"], "tool")
                self.assertTrue(current["transcript_access"])
                self.assertEqual(current["rounds"], [])
                for turn, enabled in zip(self.client.get(chat).json()["turns"], (False, True), strict=True):
                    saved = self.client.get(f"{chat}/turns/{turn['id']}").json()
                    self.assertIs(saved["transcript_access"], enabled)
                    self.assertNotIn("transcript_access", turn)
                for index in (-4, -3):
                    self.assertNotIn("/chat.json", self.requests[index]["instructions"])
                self.assertEqual(self.requests[-2]["messages"][2]["role"], "tool")
                self.assertIn("/chat.json", self.requests[-2]["instructions"])
