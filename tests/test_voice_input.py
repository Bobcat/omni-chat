import json
import unittest

import httpx

from app.config import CONFIG_DIR, PCM_BYTES_PER_MS, VoiceSettings
from app.conversation.controller import Conversation
from app.conversation.live_voice import VoiceSession
from app.upstreams.asr_pool import ASRPool, ASRPoolError


class SpeechDetector:
    speech = False

    def should_enqueue_pcm16(self, pcm, **kwargs):
        return {
            "allow": self.speech,
            "reason": "speech" if self.speech else "silence",
        }


class TestSocket:
    async def send_json(self, event):
        pass


class VoiceInputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.fail_next_decode = False
        self.detector = SpeechDetector()
        settings = VoiceSettings(json.loads((CONFIG_DIR / "settings.json").read_text())["live"])

        def handle_request(request):
            if request.method == "POST":
                body = request.read()
                fields = body.split(b'name="request_json"\r\n\r\n', 1)
                self.requests.append(json.loads(fields[1].split(b"\r\n", 1)[0]))
                return httpx.Response(202)
            if self.fail_next_decode:
                self.fail_next_decode = False
                return httpx.Response(200, json={"state": "failed"})
            return httpx.Response(200, json={
                "state": "completed", "response": {"result": {"text": ""}},
            })

        client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://asr-pool",
            transport=httpx.MockTransport(handle_request),
        ))
        self.session = VoiceSession(
            TestSocket(), Conversation(), ASRPool(client, 2), None, settings, None, language="nl"
        )

    async def receive_audio(self, *, speech):
        self.detector.speech = speech
        frame = bytes(80 * PCM_BYTES_PER_MS)
        await self.session._audio(frame, self.detector)
        await self.session._advance(self.detector)

    async def test_isolated_speech_detection_cannot_force_an_asr_request(self):
        await self.receive_audio(speech=True)
        self.assertIsNotNone(self.session.runner)

        for _ in range(7):
            await self.receive_audio(speech=False)

        self.assertIsNone(self.session.runner)
        self.assertIsNone(self.session.work)
        self.assertEqual(self.requests, [])

    async def test_asr_request_uses_selected_language_after_speech_gate_opens(self):
        for _ in range(3):
            await self.receive_audio(speech=False)
        await self.receive_audio(speech=True)
        self.assertIsNone(self.session.work)
        await self.receive_audio(speech=True)
        await self.session.work

        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0]["options"]["language"], "nl")
        self.assertTrue(self.requests[0]["options"]["vad_filter"])

    async def test_voice_language_update_applies_to_the_next_turn(self):
        self.session._begin_turn(b"")
        previous = self.session.runner
        await self.session._control({"type": "set_language", "language": "en"})
        self.assertEqual(previous.language, "nl")
        self.session._begin_turn(b"")
        self.assertEqual(self.session.runner.language, "en")
        await self.session._control({"type": "set_language", "language": "auto"})
        self.session._begin_turn(b"")
        self.assertIsNone(self.session.runner.language)
        with self.assertRaisesRegex(ValueError, "Invalid voice language"):
            await self.session._control({"type": "set_language", "language": "english"})

    async def receive_failed_preview(self):
        for _ in range(3):
            await self.receive_audio(speech=False)
        self.fail_next_decode = True
        await self.receive_audio(speech=True)
        await self.receive_audio(speech=True)
        with self.assertLogs("app.conversation.live_voice", level="WARNING"):
            failed = await self.session.work
        self.assertFalse(failed.ok)
        runner = self.session.runner
        runner.apply_result(failed)
        self.session.work = None
        await self.session._advance(self.detector)
        self.assertIsNone(self.session.work)
        return runner

    async def test_failed_preview_leaves_audio_for_final_decode(self):
        runner = await self.receive_failed_preview()
        runner.finalize_input()
        self.session.ending = True
        await self.session._advance(self.detector)
        result = await self.session.work
        self.assertTrue(result.ok)
        first, final = self.requests
        self.assertEqual(first["audio"]["duration_ms"], final["audio"]["duration_ms"])

    async def test_failed_final_decode_still_reports_error(self):
        runner = await self.receive_failed_preview()
        self.fail_next_decode = True
        runner.finalize_input()
        self.session.ending = True
        await self.session._advance(self.detector)
        with self.assertRaises(ASRPoolError):
            await self.session.work

    async def test_audio_during_final_decode_remains_available(self):
        self.session._begin_turn(b"")
        self.session.runner.finalize_input()
        self.session.ending = True
        frame = b"\x01\x00" * (40 * PCM_BYTES_PER_MS)
        await self.session._audio(frame, self.detector)
        await self.session._advance(self.detector)

        self.assertFalse(self.session.ending)
        self.assertEqual(self.session.audio_ms, 80)
        self.assertEqual(self.session.recent, frame)

    async def test_speech_can_pause_and_interrupt_playback(self):
        self.session.tts = object()
        self.session.response_id = "playing"

        await self.receive_audio(speech=True)
        self.assertTrue(self.session.paused)
        await self.receive_audio(speech=False)
        self.assertFalse(self.session.paused)
        self.assertEqual(self.session.response_id, "playing")

        for _ in range(8):
            await self.receive_audio(speech=True)
        self.assertEqual(self.session.stopping_response_id, "playing")
        self.assertIsNone(self.session.response_id)
        self.assertIsNotNone(self.session.runner)
