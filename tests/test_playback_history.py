from types import SimpleNamespace
import unittest

from app.conversation.controller import Conversation
from app.conversation.live_voice import VoiceSession
from app.prompts import DEFAULT_INTERRUPTION_INSTRUCTIONS, INTERRUPTED_MARKER


class TestPool:
    def __init__(self):
        self.calls = []

    async def stream_reply(self, messages, *, instructions, **kwargs):
        self.calls.append((messages, instructions))
        yield "Eerst dit. Daarna dat."


class TestSocket:
    def __init__(self):
        self.events = []

    async def send_json(self, event):
        self.events.append(event)


class PlaybackHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.chat = Conversation()
        self.pool = TestPool()
        self.socket = TestSocket()
        self.session = VoiceSession(
            self.socket, self.chat, None, self.pool,
            SimpleNamespace(turn_silence_ms=560, interrupt_ms=560), object(),
        )
        self.session.response_id = "first"
        events = [event async for event in self.chat.reply(
            self.pool, "Leg het uit.", spoken=True, response_id="first"
        )]
        self.assertEqual(events[-1], {"type": "done"})
        self.chat.playback.segments.extend([(1, "Eerst dit."), (1, "Daarna dat.")])
        self.chat.playback.audio_finished = True

    async def test_barge_in_after_generation_uses_only_played_segments(self):
        await self.session._control({
            "type": "playback_progress", "response_id": "first", "played_through": 1,
        })
        await self.session._interrupt()
        self.assertEqual(self.session.stopping_response_id, "first")
        self.assertEqual(self.chat.turns, [])
        blocked = [event async for event in self.chat.reply(self.pool, "Te vroeg")]
        self.assertEqual(blocked[0]["type"], "error")
        await self.session._control({
            "type": "playback_stopped", "response_id": "first", "played_through": 0,
        })
        self.assertIsNone(self.session.stopping_response_id)
        self.assertEqual(self.socket.events[-1]["turn"]["assistant"], "Eerst dit.")
        self.assertEqual(self.chat.turns[-1].assistant, "Eerst dit.")

        async for _ in self.chat.reply(self.pool, "Even wachten."):
            pass
        async for _ in self.chat.reply(self.pool, "Ga verder."):
            pass
        messages, instructions = self.pool.calls[-1]
        self.assertIn(DEFAULT_INTERRUPTION_INSTRUCTIONS, instructions)
        self.assertEqual(messages[1]["content"], "Eerst dit.\n\n" + INTERRUPTED_MARKER)

    async def test_completed_playback_commits_both_segments(self):
        await self.session._control({
            "type": "playback_ended", "response_id": "first", "played_through": 2,
        })
        self.assertIsNone(self.session.response_id)
        self.assertEqual(self.chat.turns[-1].assistant, "Eerst dit. Daarna dat.")
        self.assertEqual(self.socket.events[-1]["turn"]["status"], "completed")
        async for _ in self.chat.reply(self.pool, "Dank je."):
            pass
        self.assertNotIn(DEFAULT_INTERRUPTION_INSTRUCTIONS, self.pool.calls[-1][-1])
        self.assertEqual(self.pool.calls[-1][0][1]["content"], "Eerst dit. Daarna dat.")

    async def test_typed_cancellation_commits_its_playback_snapshot(self):
        await self.session._control({
            "type": "cancel_reply", "response_id": "first", "played_through": 1,
        })
        self.assertEqual([event["type"] for event in self.socket.events], [
            "interrupted", "playback_committed",
        ])
        self.assertEqual(self.chat.turns[-1].assistant, "Eerst dit.")
        self.assertIsNone(self.session.stopping_response_id)

    async def test_stale_report_cannot_commit_a_new_reply(self):
        await self.session._interrupt()
        await self.session._control({
            "type": "playback_stopped", "response_id": "first", "played_through": 0,
        })
        self.session.response_id = "next"
        async for _ in self.chat.reply(self.pool, "Andere vraag.", spoken=True, response_id="next"):
            pass
        await self.session._control({
            "type": "playback_stopped", "response_id": "first", "played_through": 2,
        })
        self.assertEqual(self.chat.playback.response_id, "next")
        self.assertEqual(self.chat.playback.played_through, 0)
        self.assertEqual(self.chat.turns, [])
