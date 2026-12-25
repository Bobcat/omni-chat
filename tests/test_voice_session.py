import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import grpc

from app.conversation.controller import Conversation
from app.conversation.live_voice import VoiceSession
from app.conversation.tool_selection import select_reply_tools
from app.files import TemporaryFiles
from app.tools.web_search import WebSearch
from app.upstreams.llm.client import PoolError
from app.upstreams.sandbox.client import ProgramResult
from app.upstreams.sandbox.files import Entry
from test_tool_history import PYTHON, SEARCH
from app.upstreams.tts.proto import tts_pb2


class TestSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.audio = []

    async def receive(self):
        return await self.incoming.get()

    async def send_json(self, event):
        self.outgoing.put_nowait(event)

    async def send_bytes(self, data):
        self.audio.append(data)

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
    async def test_download_label_is_spoken_and_the_played_link_stays_in_history(self):
        link = "[Download](<attachment:/output/rapport. maart (1).csv>)"
        spoken = []

        class Pool:
            async def stream_reply(self, messages, **kwargs):
                for char in f"Hier. {link}. [Meer](attachment:/output/meer.csv)":
                    yield char

        class Speech:
            async def speak(self, text, consumer):
                spoken.append(text)
                yield tts_pb2.SynthesisEvent(audio_chunk=tts_pb2.AudioChunk(pcm=b"\x01\x00"))

        chat = Conversation()
        session = VoiceSession(TestSocket(), chat, None, Pool(), SimpleNamespace(
            turn_silence_ms=560, interrupt_ms=560,
        ), Speech())
        await session._reply("Geef me de links.", "reply")
        self.assertEqual(spoken, ["Hier.", "Download.", "Meer"])
        chat.mark_played("reply", 2)
        chat.finish_playback("reply", interrupted=True)
        self.assertEqual(chat.turns[-1].assistant, f"Hier. {link}.")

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
        [turn] = chat.turns
        self.assertEqual((turn.user, turn.assistant), ("Leg het uit.", "Eerst dit. Daarna dat."))

    async def test_unsaved_playback_reports_the_matching_reply_and_file_changes(self):
        socket, pool, chat = await self.start_reply()

        def fail(turn):
            raise PoolError("Storage full.")

        chat.save_turn = fail
        chat.playback.turn.rounds[0]["tools"] = [{"outcome": "succeeded", "files": "changed"}]
        pool.continue_reply.set()
        await socket.wait_for("done")
        error = await socket.wait_for("error")
        self.assertEqual(error["response_id"], "reply")
        self.assertTrue(error["unsaved"])
        self.assertEqual((error["files"], error["text"]), ("changed", "Eerst dit. Daarna dat."))
        self.assertIsNone(chat.playback)
        self.assertFalse(chat.turns)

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
        [turn] = chat.turns
        self.assertEqual((turn.user, turn.assistant), ("Leg het uit.", "Eerst dit. "))

    async def test_failed_spoken_reply_commits_visible_text_once_after_tts_failure(self):
        socket, pool, chat = await self.start_reply(fail=True)
        pool.continue_reply.set()
        error = await socket.wait_for("error")
        self.assertEqual(error["message"], "Model offline.")
        self.assertEqual(error["text"], "Eerst dit. ")
        [turn] = chat.turns
        self.assertEqual((turn.status, turn.assistant), ("failed", "Eerst dit. "))
        self.assertEqual(chat._model_history("none"), [])
        self.assertIsNone(chat.playback)
        self.assertIsNone(chat.finish_playback("reply", interrupted=True))
        self.assertEqual(chat.turns, [turn])

    async def test_playback_reports_the_limit_only_after_the_answer_was_played(self):
        class Pool:
            async def stream_reply(self, messages, *, round_details, **kwargs):
                yield "Part of an answer."
                round_details["finish_reason"] = "length"

        class Speech:
            async def speak(self, text, consumer):
                yield tts_pb2.SynthesisEvent(audio_chunk=tts_pb2.AudioChunk(pcm=b"\\x01\\x00"))

        for interrupted in (False, True):
            socket, chat = TestSocket(), Conversation()
            settings = SimpleNamespace(turn_silence_ms=560, interrupt_ms=560)
            session = VoiceSession(socket, chat, None, Pool(), settings, Speech())
            await session._reply("Question", "v")
            self.assertNotIn("answer_truncated", await socket.wait_for("done"))
            chat.mark_played("v", 1)
            await session._commit_playback("v", interrupted=interrupted)
            event = await socket.wait_for("playback_committed")
            self.assertEqual(event.get("answer_truncated", False), not interrupted)
            self.assertEqual(event.get("answer_truncated"), chat.turns[0].for_browser().get("answer_truncated"))

    async def test_interrupted_playback_reports_a_later_program_that_already_saved(self):
        class Pool:
            async def stream_reply(self, *args, **kwargs):
                yield [SEARCH, PYTHON]

        async def search(request):
            await asyncio.Event().wait()

        async def run(deadline, *, on_admitted, **kwargs):
            on_admitted()
            return ProgramResult("hidden stdout", output=(Entry("output/x", b"report", 1),))

        socket, chat = TestSocket(), Conversation()
        files = {}
        handlers = select_reply_tools(SimpleNamespace(search=search, prepare=WebSearch.prepare), owner="guest",
                                      runner=SimpleNamespace(available=True, run=run),
                                      files=TemporaryFiles(files, lambda: True))
        session = VoiceSession(socket, chat, None, Pool(), SimpleNamespace(turn_silence_ms=560, interrupt_ms=560),
                               FailingSpeech(), tools_for_reply=lambda: handlers)
        session.response_id = "v"
        session.reply = asyncio.create_task(session._reply("Question", "v"))
        try:
            async with asyncio.timeout(2):
                while "output/x" not in files:
                    await asyncio.sleep(0)
        finally:
            await session._interrupt()
        await session._control({"type": "playback_stopped", "response_id": "v", "played_through": 0})
        event = await socket.wait_for("playback_committed")
        self.assertEqual(event["files"], "changed")
        self.assertEqual(event["tool_activity"], chat.turns[0].for_browser()["tool_activity"])
        self.assertEqual([row["status"] for row in event["tool_activity"]], ["interrupted", "completed"])
        self.assertNotIn("hidden stdout", repr(event))

    async def test_barge_in_cancels_parallel_searches_sandbox_and_speech(self):
        queries = ("weer", "wedstrijd")
        searching = {query: asyncio.Event() for query in queries}
        admitted = asyncio.Event()
        cancelled = set()

        async def search(request):
            query = request.arguments["query"]
            searching[query].set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.add(query)

        async def run(deadline, *, on_admitted, **kwargs):
            on_admitted()
            admitted.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.add("python")

        class Pool:
            async def stream_reply(self, messages, **kwargs):
                if messages[-1] == {"role": "user", "content": "Volgende vraag."}:
                    yield "Nieuw antwoord."
                    return
                yield "Ik kijk even. Een ogenblik. "
                yield [
                    {"id": query, "type": "function", "function": {"name": "web_search", "arguments": json.dumps({
                        "query": query, "language": "nl",
                    })}}
                    for query in queries
                ] + [{"id": "p", "type": "function", "function": {
                    "name": "run_python", "arguments": '{"code":"print(2)"}',
                }}]

        speaking = asyncio.Event()
        stopped_speech = asyncio.Event()

        class Speech:
            async def speak(self, text, consumer):
                yield tts_pb2.SynthesisEvent(started=tts_pb2.Started(sample_rate_hz=16000, channel_count=1))
                yield tts_pb2.SynthesisEvent(audio_chunk=tts_pb2.AudioChunk(pcm=b"\x01\x00"))
                if text == "Een ogenblik.":
                    speaking.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped_speech.set()

        socket = TestSocket()
        chat = Conversation()
        web_search = WebSearch(None)
        runner = SimpleNamespace(available=True, run=run)
        session = VoiceSession(socket, chat, None, Pool(), SimpleNamespace(
            turn_silence_ms=560, interrupt_ms=560,
        ), Speech(), tools_for_reply=lambda: select_reply_tools(web_search, owner="guest", runner=runner))
        with patch.object(web_search, "search", side_effect=search):
            session.response_id = "first"
            session.reply = asyncio.create_task(session._reply("Zoek dit op.", "first"))
            try:
                async with asyncio.timeout(2):
                    for started in (*searching.values(), admitted, speaking):
                        await started.wait()
                chat.mark_played("first", 1)
                await session._overlap(b"\x01\x00", True)
                session.audio_ms += 560
                with patch.object(session, "_begin_turn"):
                    await session._overlap(b"\x01\x00", True)
            finally:
                if session.reply is not None:
                    session.reply.cancel()
                    await asyncio.gather(session.reply, return_exceptions=True)

        await session._control({
            "type": "playback_stopped", "response_id": "first", "played_through": 1,
        })
        self.assertEqual(cancelled, {*queries, "python"})
        self.assertTrue(stopped_speech.is_set())
        self.assertEqual(chat.turns[-1].assistant, "Ik kijk even.")
        await socket.wait_for("interrupted")
        await socket.wait_for("playback_committed")
        self.assertTrue(socket.outgoing.empty())
        self.assertEqual(len(socket.audio), 2)

        session.response_id = "next"
        self.assertTrue(await session._reply("Volgende vraag.", "next"))
        self.assertEqual(await socket.wait_for("delta"), {"type": "delta", "text": "Nieuw antwoord."})
        self.assertEqual(len(socket.audio), 3)
