import json
from unittest.mock import patch
from uuid import uuid4

from app.agent.prompts import history as prompts
from app.api.access import GUEST_COOKIE
from app.chats.store import ChatStore
from app.main import app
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
