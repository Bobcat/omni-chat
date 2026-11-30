from time import monotonic
from types import SimpleNamespace
from uuid import UUID
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import CONVERSATION_IDLE_S, MAX_MESSAGE_CHARS, app


class TestPool:
    async def stream_reply(self, messages, **kwargs):
        yield "Antwoord."


class ConversationRoutesTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.conversations = self.enterContext(patch.dict(app.state._state, {
            "conversations": {},
            "web_search": None,
            "llm_pool": TestPool(),
            "asr_pool": None,
            "tts_pool": None,
            "voice_settings": SimpleNamespace(
                language=None,
                turn_silence_ms=560,
                interrupt_ms=560,
                runner=SimpleNamespace(vad=SimpleNamespace(enabled=True, venv="test")),
            ),
        }))["conversations"]

    def new_chat(self):
        response = self.client.post("/api/conversations")
        self.assertEqual(response.status_code, 201)
        return UUID(response.json()["id"])

    def test_text_limit_rejects_only_the_oversized_message(self):
        messages = f"/api/conversations/{self.new_chat()}/messages"
        failed = self.client.post(messages, json={"text": "x" * (MAX_MESSAGE_CHARS + 1)})
        self.assertEqual(failed.status_code, 422)
        self.assertEqual(failed.json()["detail"], "Messages can contain up to 16,000 characters.")
        valid = self.client.post(messages, json={"text": "x" * MAX_MESSAGE_CHARS})
        self.assertEqual(valid.status_code, 200)

    def test_new_chat_evicts_idle_conversations_and_keeps_open_voice(self):
        idle = self.new_chat()
        active = self.new_chat()
        cutoff = monotonic() - CONVERSATION_IDLE_S - 1
        self.conversations[idle].last_activity = cutoff
        self.conversations[active].last_activity = cutoff

        async def run(session):
            await session.socket.send_json({"type": "voice_ready"})
            await session.socket.receive()

        with patch("app.main.VoiceSession.run", new=run):
            with self.client.websocket_connect(f"/api/conversations/{active}/voice") as socket:
                self.assertEqual(socket.receive_json()["type"], "voice_ready")
                new = self.new_chat()
                self.assertNotIn(idle, self.conversations)
                self.assertIn(active, self.conversations)
                self.assertIn(new, self.conversations)
                expired = self.client.post(f"/api/conversations/{idle}/messages", json={"text": "Hallo"})
                self.assertEqual(expired.status_code, 404)
                self.assertIn("Reload the page", expired.json()["detail"])
        self.assertEqual(self.conversations[active].voice_connections, 0)
        self.assertGreater(self.conversations[active].last_activity, cutoff)
