import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import grpc

from app.conversation.controller import Conversation
from app.conversation.live_voice import VoiceSession
from app.upstreams.llm_pool import PoolError
from app.upstreams.tts_proto import tts_pb2


class TestSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    async def receive(self):
        return await self.incoming.get()

    async def send_json(self, event):
        self.outgoing.put_nowait(event)

    async def wait_for(self, kind):
        async with asyncio.timeout(2):
            while (event := await self.outgoing.get())["type"] != kind:
                pass
        return event


class TestLLM:
    def __init__(self, *, fail=False):
        self.continue_reply = asyncio.Event()
        self.fail = fail

    async def stream_reply(self, messages, **kwargs):
        yield "Eerst dit. "
        await self.continue_reply.wait()
        if self.fail:
            raise PoolError("Model offline.")
        yield "Daarna dat."


class FailingSpeech:
    async def speak(self, text, consumer):
        yield tts_pb2.SynthesisEvent(started=tts_pb2.Started(
            sample_rate_hz=16000, channel_count=1,
        ))
        raise grpc.aio.AioRpcError(
            grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata()
        )


class VoiceSessionTests(unittest.IsolatedAsyncioTestCase):
    async def start_reply(self, *, fail=False):
        socket = TestSocket()
        pool = TestLLM(fail=fail)
        chat = Conversation()
        settings = SimpleNamespace(
            turn_silence_ms=560, interrupt_ms=560, runner=SimpleNamespace(vad=None),
        )
        session = VoiceSession(socket, chat, None, pool, settings, FailingSpeech())
        session.response_id = "reply"
        session.reply = asyncio.create_task(session._reply("Leg het uit.", "reply"))
        self.enterContext(patch("app.conversation.live_voice.SileroVadGate"))
        run = asyncio.create_task(session.run())

        async def disconnect():
            socket.incoming.put_nowait({"type": "websocket.disconnect"})
            await asyncio.wait_for(run, timeout=2)

        self.addAsyncCleanup(disconnect)
        with self.assertLogs("app.conversation.live_voice", level="ERROR"):
            await socket.wait_for("audio_error")
        return socket, pool, chat

    async def test_completed_reply_is_kept_as_text_after_tts_failure(self):
        socket, pool, chat = await self.start_reply()
        pool.continue_reply.set()
        committed = await socket.wait_for("playback_committed")
        self.assertFalse(committed["interrupted"])
        self.assertEqual(committed["text"], "Eerst dit. Daarna dat.")
        self.assertEqual(chat.messages, [
            {"role": "user", "content": "Leg het uit."},
            {"role": "assistant", "content": "Eerst dit. Daarna dat."},
        ])

    async def test_interrupted_text_is_kept_after_tts_failure(self):
        socket, pool, chat = await self.start_reply()
        self.assertFalse(pool.continue_reply.is_set())
        socket.incoming.put_nowait({
            "type": "websocket.receive",
            "text": json.dumps({
                "type": "cancel_reply", "response_id": "reply", "played_through": 0,
            }),
        })
        await socket.wait_for("interrupted")
        committed = await socket.wait_for("playback_committed")
        self.assertTrue(committed["interrupted"])
        self.assertEqual(committed["text"], "Eerst dit. ")
        self.assertEqual(chat.messages, [
            {"role": "user", "content": "Leg het uit."},
            {"role": "assistant", "content": "Eerst dit. "},
        ])

    async def test_failed_spoken_reply_is_not_committed(self):
        socket, pool, chat = await self.start_reply(fail=True)
        pool.continue_reply.set()
        error = await socket.wait_for("error")
        self.assertEqual(error["message"], "Model offline.")
        await socket.wait_for("playback_committed")
        self.assertEqual(chat.messages, [])
        self.assertIsNone(chat.playback)
