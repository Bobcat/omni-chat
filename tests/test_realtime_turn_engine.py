import unittest

from app.conversation.realtime_turn_engine import RealtimeTurnEngine


class RealtimeTurnEngineTests(unittest.TestCase):
    def test_short_pause_keeps_turn_open(self):
        engine = RealtimeTurnEngine(silence_ms=500)
        self.assertFalse(engine.observe(audio_ms=300, speech=True))
        self.assertFalse(engine.observe(audio_ms=700, speech=False))
        self.assertFalse(engine.observe(audio_ms=750, speech=True))
        self.assertFalse(engine.observe(audio_ms=1100, speech=False))
        self.assertTrue(engine.observe(audio_ms=1250, speech=False))

    def test_silence_closes_only_one_turn(self):
        engine = RealtimeTurnEngine(silence_ms=500)
        self.assertFalse(engine.observe(audio_ms=500, speech=False))
        self.assertFalse(engine.observe(audio_ms=600, speech=True))
        self.assertTrue(engine.observe(audio_ms=1100, speech=False))
        self.assertFalse(engine.observe(audio_ms=1800, speech=False))

    def test_short_overlap_pauses_and_resumes(self):
        engine = RealtimeTurnEngine(silence_ms=500, interrupt_ms=500)
        self.assertEqual(engine.observe_overlap(audio_ms=100, speech=True, playing=True), "pause")
        self.assertIsNone(engine.observe_overlap(audio_ms=400, speech=True, playing=True))
        self.assertEqual(engine.observe_overlap(audio_ms=450, speech=False, playing=True), "resume")

    def test_sustained_overlap_yields(self):
        engine = RealtimeTurnEngine(silence_ms=500, interrupt_ms=500)
        self.assertEqual(engine.observe_overlap(audio_ms=100, speech=True, playing=True), "pause")
        self.assertEqual(engine.observe_overlap(audio_ms=600, speech=True, playing=True), "yield")
        self.assertIsNone(engine.overlap_started_ms)
