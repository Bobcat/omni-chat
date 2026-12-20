import asyncio
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from app import prompts
from app.config import LIMITS
from app.conversation.controller import Conversation
from app.conversation.model import ChatTurn
from app.conversation.store import ChatStore
from app.conversation.tool_selection import select_reply_tools
from app.conversation.transcription import Transcriptions, transcript_text
from app.main import GUEST_COOKIE, app
from app.tools.contract import Deferred
from app.tools.transcribe_audio import TranscribeAudio
from app.tools.web_search import SearchResult, WebSearch
from app.upstreams.asr.worker import ASRWorker
from app.upstreams.llm.client import LLMPool, PoolError


SRT = "1\n00:00:00,000 --> 00:00:01,000\nThe first line.\nA second line.\n\n2\n00:00:02,000 --> 00:00:03,000\n42\n"


def call(name, id_, **args):
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class StubSearch:
    market = ""
    prepare = staticmethod(WebSearch.prepare)

    async def search(self, request):
        return [SearchResult(request.query, "https://example.test/", "Evidence")]


class StubPool:
    model = "test-model"

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.requests = []

    async def loaded_chat_models(self, *, include_remote=False):
        return {self.model: {"ordered_system_messages": True}}

    def is_remote_chat_model(self, model):
        return False

    async def stream_reply(self, messages, **kwargs):
        self.requests.append((list(messages), kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        yield reply


class DeferredToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_batch_keeps_search_budget_and_filters_raw_tool_text(self):
        calls = [call("web_search", f"search-{i}", query=f"question {i}", language="en") for i in range(4)]
        calls.insert(2, call("transcribe_audio", "audio", attachment_id="attachment"))
        requests = []
        answer = "The search found evidence [1]. The audio job is queued."

        def llm_pool(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                events = [("response.completed", {"tool_calls": calls})]
            else:
                pieces = [
                    "<tool_ca", "ll>\n<function=web_search>\n",
                    "<parameter=query>fifth search</parameter>\n</function></tool_call>",
                    answer,
                ]
                events = [("response.output_text.delta", {"delta": piece}) for piece in pieces]
                events.append(("response.completed", {}))
            return httpx.Response(200, text="".join(
                f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events
            ))

        conversation = Conversation()
        audio = TranscribeAudio("attachment", lambda: Deferred("job", "pending"))
        handlers = select_reply_tools(StubSearch(), other_tools=[audio])
        async with httpx.AsyncClient(base_url="http://llm-pool", transport=httpx.MockTransport(llm_pool)) as client:
            pool = LLMPool(client, "test-model")
            events = [event async for event in conversation.reply(
                pool, "Look up both and transcribe", handlers=handlers, finish_deferred=lambda turn: turn,
            )]

        self.assertEqual(len(requests), 2)
        self.assertEqual({tool["function"]["name"] for tool in requests[0]["tools"]}, {"web_search", "transcribe_audio"})
        self.assertNotIn("tools", requests[1])
        self.assertCountEqual(
            [event["id"] for event in events if event.get("status") == "completed"],
            [c["id"] for c in calls if c["id"] != "audio"],
        )
        self.assertEqual(
            [(event["id"], event["job_id"]) for event in events if event.get("status") == "accepted"],
            [("audio", "job")],
        )
        self.assertEqual("".join(event["text"] for event in events if event["type"] == "delta"), answer)
        self.assertEqual(conversation.messages[-1], {"role": "assistant", "content": answer})
        self.assertEqual(events[-1], {"type": "done"})
        outputs = [m for m in requests[1]["messages"] if m["role"] == "tool"]
        self.assertEqual([o["tool_call_id"] for o in outputs], [c["id"] for c in calls])
        self.assertEqual([json.loads(o["content"])["results"][0]["number"] for o in outputs if o["tool_call_id"] != "audio"], [1, 2, 3, 4])

    async def test_late_first_token_retries_without_any_tool_once(self):
        class LatePool(StubPool):
            async def stream_reply(self, messages, **kwargs):
                self.requests.append((messages, kwargs))
                round_number = len(self.requests)
                if round_number == 1:
                    yield [call("web_search", "id-1", query="weather", language="en")]
                elif round_number == 2:
                    await asyncio.sleep(.2)
                else:
                    yield "An answer with the available evidence."

        pool = LatePool()
        conversation = Conversation()
        audio = TranscribeAudio("attachment", lambda: Deferred("job", "pending"))
        handlers = select_reply_tools(StubSearch(), other_tools=[audio])
        with patch.multiple("app.conversation.controller", REPLY_TIMEOUT_S=.5, FINAL_REPLY_RESERVE_S=.45):
            events = [event async for event in conversation.reply(pool, "Look it up", handlers=handlers)]
        self.assertEqual(len(pool.requests), 3)
        self.assertEqual(pool.requests[-1][1]["tools"], [])
        self.assertEqual(events[-1], {"type": "done"})

    async def test_closing_reply_after_acceptance_finishes_deferred_turn_once(self):
        turns = []

        def finish(turn):
            turns.append(turn)
            return turn

        pool = StubPool([[call("transcribe_audio", "audio", attachment_id="attachment")]])
        conversation = Conversation()
        events = conversation.reply(pool, "Transcribe it", handlers=[
            TranscribeAudio("attachment", lambda: Deferred("job", "pending")),
        ], finish_deferred=finish)
        async for event in events:
            if event.get("status") == "accepted":
                break
        await events.aclose()
        self.assertEqual(len(turns), 1)
        self.assertEqual(conversation.messages[0]["content"], "Transcribe it")


class TranscriptionWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.pool = StubPool()
        self.store = ChatStore(self.root / "chat.sqlite3")
        for key in ("chat_store", "transcription", "llm_pool", "conversations", "web_search"):
            previous = getattr(app.state, key, None)
            self.addCleanup(setattr, app.state, key, previous)
        self.service = Transcriptions(self.store, ASRWorker(self.root / "queue"), self.pool)
        app.state.chat_store = self.store
        app.state.transcription = self.service
        app.state.llm_pool = self.pool
        app.state.conversations = {}
        app.state.web_search = None
        origin = "http://127.0.0.1:8016"
        self.client = TestClient(app, base_url=origin, headers={"Origin": origin}, client=("127.0.0.1", 52000))
        self.other = TestClient(app, base_url=origin, headers={"Origin": origin}, client=("127.0.0.1", 52000))
        self.addCleanup(self.client.close)
        self.addCleanup(self.other.close)
        self.base = "/api/conversations/" + self.client.post("/api/conversations").json()["id"]
        self.client.headers["Cookie"] = f"{GUEST_COOKIE}={self.client.cookies[GUEST_COOKIE]}"
        self.other.post("/api/conversations")
        self.other.headers["Cookie"] = f"{GUEST_COOKIE}={self.other.cookies[GUEST_COOKIE]}"
        self.assertEqual(self.other.post(self.base + "/attachments", headers={"X-Upload-Name": "audio.mp3"}, content=b"x").status_code, 404)

    def attach(self, duration_ms=2400):
        sandbox = SimpleNamespace(inspect_mp3=AsyncMock(return_value=duration_ms))
        with patch.object(self.service, "sandbox_pool", sandbox):
            response = self.client.post(self.base + "/attachments", headers={"X-Upload-Name": "opname.mp3"}, content=b"fake MP3")
        self.assertEqual(response.status_code, 201)
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        self.assertEqual(sandbox.inspect_mp3.await_args.kwargs["fairness_key"], owner)
        return response.json()["id"]

    def test_failed_audio_inspection_leaves_no_attachment(self):
        unavailable = "The audio file could not be inspected."
        cases = (
            (ValueError("The attachment is not a readable MP3 file."), 422, "The attachment is not a readable MP3 file."),
            (ValueError("MP3 recordings can be up to 2 hours long."), 422, "MP3 recordings can be up to 2 hours long."),
            (OSError("probe unavailable"), 503, unavailable),
            (TimeoutError("probe timed out"), 503, unavailable),
        )
        for error, status, detail in cases:
            with self.subTest(error=error):
                with patch.object(self.service, "inspect_audio", side_effect=error) as inspect_audio:
                    response = self.client.post(self.base + "/attachments", headers={"X-Upload-Name": "opname.mp3"}, content=b"test bytes")
                inspect_audio.assert_awaited_once()
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json(), {"detail": detail})
                self.assertEqual(list(self.service.audio_root.iterdir()), [])
                self.assertEqual(self.store.audio_ids(self.base.rsplit("/", 1)[1]), [])

    def test_upload_with_no_runner_never_starts_a_host_process(self):
        with patch("asyncio.create_subprocess_exec", side_effect=AssertionError("Host parser")) as spawn:
            response = self.client.post(self.base + "/attachments", headers={"X-Upload-Name": "opname.mp3"}, content=b"bytes")
        self.assertEqual(response.status_code, 503)
        spawn.assert_not_called()
        self.assertEqual(list(self.service.audio_root.iterdir()), [])

    def send(self, attachment, final="The job is queued."):
        self.pool.replies.extend([[call("transcribe_audio", "audio-call", attachment_id=attachment)], final])
        response = self.client.post(self.base + "/messages", json={"text": "Transcribe this", "attachment_id": attachment})
        self.assertEqual(response.status_code, 200)
        return [json.loads(line) for line in response.text.splitlines()]

    def test_attachment_to_download_and_summary_in_original_turn(self):
        attachment = self.attach()
        events = self.send(attachment, PoolError("Model stopped"))
        self.assertEqual(events[-1]["type"], "error")
        job_id = next(event["job_id"] for event in events if event.get("status") == "accepted")
        path = self.base + "/jobs/" + job_id
        first = self.client.get(self.base).json()
        self.assertEqual(len(first["turns"]), 1)
        self.assertEqual(first["turns"][0]["id"], first["jobs"][0]["turn_id"])
        self.assertEqual(first["turns"][0]["assistant"], "Audio transcription was queued.")
        self.assertEqual(self.other.get(path).status_code, 404)
        self.assertEqual(self.other.get(path + "/download").status_code, 404)
        self.assertEqual(self.client.get(path + "/download").status_code, 404)
        self.assertNotIn("transcript", self.client.get(path).json())
        self.pool.replies.append("Yes, we can continue chatting.")
        follow_up = self.client.post(self.base + "/messages", json={"text": "Can we keep chatting?"})
        self.assertIn("Yes, we can continue chatting.", follow_up.text)
        self.assertEqual(len(self.client.get(self.base).json()["turns"]), 2)
        asyncio.run(self.service.tick())
        job = self.service.worker.find(job_id)
        self.assertEqual(job.location, "inbox")
        self.assertEqual((job.path / "input/audio.mp3").read_bytes(), b"fake MP3")

        running = job.path.parent.parent / "running" / job_id
        job.path.rename(running)
        (running / "status.json").write_text(json.dumps({
            "state": "running", "asr_progress": .42, "asr_eta_remaining_s": 45,
        }))
        status = self.client.get(path).json()
        self.assertEqual((status["progress"], status["eta_remaining_s"]), (.42, 45))
        app.state.conversations = {}
        self.service = Transcriptions(ChatStore(self.store.path), ASRWorker(self.root / "queue"), self.pool)
        app.state.transcription = self.service
        asyncio.run(self.service.tick())
        self.assertFalse(job.path.exists())
        self.assertEqual(self.client.get(self.base).json()["jobs"][0]["id"], job_id)

        (running / "artifacts").mkdir()
        (running / "artifacts/output.srt").write_text(SRT)
        (running / "status.json").write_text('{"state":"done"}')
        running.rename(running.parent.parent / "done" / job_id)
        asyncio.run(self.service.tick())
        self.assertIsNone(self.service.worker.find(job_id))
        self.assertFalse(self.service.audio_path(attachment).exists())
        download = self.client.get(path + "/download")
        self.assertEqual(download.text, "The first line.\nA second line.\n42\n")
        self.assertIn("opname.txt", download.headers["content-disposition"])
        job = self.store.next_transcript_to_summarize()
        self.pool.replies.append("A concise summary.")
        self.store.finish_transcription_summary(job_id, asyncio.run(self.service._summarize(job)))
        messages, options = self.pool.requests[-1]
        self.assertEqual(messages, [{"role": "user", "content": (
            f"User request: {job['user_text']}\n\n"
            "Summarize this material in no more than 120 words.\n\n"
            "The first line.\nA second line.\n42\n"
        )}])
        self.assertEqual(options["instructions"], (
            prompts.DEFAULT_ASSISTANT_INSTRUCTIONS
            + prompts.DEFAULT_TRANSCRIPT_SUMMARY
            + prompts.DEFAULT_CLOCK_INSTRUCTIONS
        ))
        self.assertEqual(self.client.get(path).json()["summary"], "A concise summary.")
        restored = self.client.get(self.base).json()
        self.assertEqual(restored["jobs"][0]["turn_id"], restored["turns"][0]["id"])

    def test_summary_skips_streamed_and_completed_reasoning(self):
        async def stream_reply(messages, **kwargs):
            yield {"type": "reasoning_delta", "text": "Consider the details."}
            yield "A concise "
            yield "summary."
            yield {"type": "model_reasoning", "text": "Consider the details."}

        job = {"model": self.pool.model, "user_text": "Summarize", "transcript": "The first line."}
        with patch.object(self.pool, "stream_reply", stream_reply):
            self.assertEqual(asyncio.run(self.service._summarize(job)), "A concise summary.")

    def test_summary_rejects_tool_calls_after_reasoning(self):
        async def stream_reply(messages, **kwargs):
            yield {"type": "reasoning_delta", "text": "Look it up."}
            yield [call("web_search", "search", query="Details")]

        job = {"model": self.pool.model, "user_text": "Summarize", "transcript": "The first line."}
        with patch.object(self.pool, "stream_reply", stream_reply):
            with self.assertRaisesRegex(PoolError, "Unexpected tool call"):
                asyncio.run(self.service._summarize(job))

    def test_mp3_limit_rejects_third_upload_before_inspection(self):
        self.attach()
        self.attach()
        response = self.client.post(self.base + "/attachments", headers={"X-Upload-Name": "third.mp3"}, content=b"x")
        self.assertEqual(response.status_code, 429)
        self.assertIn("2 MP3", response.json()["detail"])
        self.assertFalse(self.service.pending_audio)

    def test_completed_and_failed_jobs_release_slots_without_losing_transcripts(self):
        chat_id = self.base.rsplit("/", 1)[1]
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        jobs = []
        for _ in range(8):
            identity = str(uuid4())
            self.service.audio_path(identity).write_bytes(b"finished")
            self.assertTrue(self.store.add_audio(owner, chat_id, identity, "test.mp3", 2400))
            job, _, _ = self.store.accept_transcription(
                owner, chat_id, identity, ChatTurn("transcribe", "queued", "local", []), 120,
            )
            self.store.finish_transcription(job, transcript="saved text")
            self.store.finish_transcription_summary(job, "saved summary")
            jobs.append(job)
        new_input = self.attach()
        self.assertEqual(list(self.service.audio_root.iterdir()), [self.service.audio_path(new_input)])
        for job in jobs:
            url = self.base + "/jobs/" + job
            self.assertEqual(self.client.get(url + "/download").text, "saved text")
            self.assertEqual(self.client.get(url).json()["summary"], "saved summary")
        self.send(new_input)
        [active] = self.store.active_transcriptions()
        self.store.finish_transcription(active["id"], error="failed")
        self.attach()
        self.assertFalse(self.service.audio_path(new_input).exists())
        self.assertEqual(self.store.transcription_job(chat_id, active["id"])["state"], "failed")

    def test_only_unused_inputs_expire_and_inflight_uploads_keep_their_slots(self):
        ready = self.attach()
        active = self.attach()
        self.send(active)
        for identity in (ready, active):
            os.utime(self.service.audio_path(identity), (0, 0))
        owner = self.store.owner(self.client.cookies[GUEST_COOKIE])
        uploading = str(uuid4())
        self.service.reserve_audio(owner, uploading)
        self.service.audio_path(uploading).write_bytes(b"upload in progress")
        os.utime(self.service.audio_path(uploading), (0, 0))
        self.assertFalse(self.service.audio_path(ready).exists())
        self.assertIsNone(self.store.audio(owner, self.base.rsplit("/", 1)[1], ready))
        self.assertEqual(set(self.service.sweep_audio()), {active, uploading})
        self.assertTrue(self.service.audio_path(active).exists())
        self.assertTrue(self.service.audio_path(uploading).exists())
        with self.assertRaisesRegex(ValueError, "2 MP3"):
            self.service.reserve_audio(owner, str(uuid4()))
        with patch("app.conversation.transcription.LIMITS", LIMITS.model_copy(update={"mp3_total": 2})):
            with self.assertRaisesRegex(ValueError, "All 2 MP3 slots"):
                self.service.reserve_audio("other", str(uuid4()))

    def test_restart_reclaims_only_owned_orphans_and_keeps_other_stores(self):
        ready = self.attach()
        previous = self.root / "audio-attachments"
        previous.mkdir(mode=0o700)
        finished = self.attach()
        self.send(finished)
        [job] = self.store.active_transcriptions()
        self.store.finish_transcription(job["id"], transcript="done")
        self.service.audio_path(ready).rename(previous / f"{ready}.mp3")
        archived = previous / f"{finished}.mp3"
        self.service.audio_path(finished).rename(archived)
        unrelated = previous / f"{uuid4()}.mp3"
        unrelated.write_bytes(b"unrelated")
        orphan = self.service.audio_path(str(uuid4()))
        orphan.write_bytes(b"incomplete upload")
        note = self.service.audio_root / "unmanaged.mp3"
        note.write_bytes(b"not an input")
        restarted = Transcriptions(self.store, self.service.worker, self.pool)
        self.assertFalse(orphan.exists())
        self.assertEqual(restarted.audio_path(ready).read_bytes(), b"fake MP3")
        self.assertEqual(unrelated.read_bytes(), b"unrelated")
        self.assertTrue(note.exists())
        other = Transcriptions(ChatStore(self.root / "other.sqlite3"), self.service.worker, self.pool)
        self.assertNotEqual(other.audio_root, restarted.audio_root)
        self.assertTrue(restarted.audio_path(ready).exists())
        self.assertTrue(archived.exists())
        self.assertNotIn(finished, restarted.sweep_audio())
        app.state.transcription = restarted
        self.assertEqual(self.client.delete(self.base).status_code, 204)
        self.assertFalse(archived.exists())
        self.assertTrue(unrelated.exists())

    def test_delete_chat_continues_after_failed_removal_in_shared_directory(self):
        previous = self.service.previous_root
        previous.mkdir(mode=0o700)
        for _ in range(2):
            identity = self.attach()
            self.send(identity)
            [job] = self.store.active_transcriptions()
            self.store.finish_transcription(job["id"], transcript="done")
            self.service.audio_path(identity).rename(previous / f"{identity}.mp3")
        restarted = Transcriptions(self.store, self.service.worker, self.pool)
        app.state.transcription = restarted
        unlink = Path.unlink
        failed = []

        def fail_first(path, *, missing_ok=False):
            if path.parent == previous and not failed:
                failed.append(path)
                raise PermissionError(str(path))
            unlink(path, missing_ok=missing_ok)

        with (
            patch.object(Path, "unlink", fail_first),
            self.assertLogs("app.conversation.transcription", "WARNING") as logs,
        ):
            self.assertEqual(self.client.delete(self.base).status_code, 204)
        self.assertEqual(self.client.get(self.base).status_code, 404)
        [warning] = logs.output
        self.assertIn("audio-attachments", warning)
        self.assertIn("Manual cleanup", warning)
        self.assertNotIn(str(self.root), warning)
        self.assertNotIn(failed[0].stem, warning)
        restarted.sweep_audio()
        self.assertEqual(list(previous.iterdir()), failed)

    def test_delete_chat_retries_private_removal_on_next_sweep(self):
        path = self.service.audio_path(self.attach())
        with (
            patch.object(Path, "unlink", side_effect=PermissionError(str(path))),
            self.assertLogs("app.conversation.transcription", "WARNING") as logs,
        ):
            self.assertEqual(self.client.delete(self.base).status_code, 204)
        [warning] = logs.output
        self.assertIn("<database>.audio", warning)
        self.assertNotIn(path.stem, warning)
        self.assertTrue(path.exists())
        self.service.sweep_audio()
        self.assertFalse(path.exists())

    def test_delete_chat_skips_unsafe_shared_directory(self):
        paths = [self.service.audio_path(self.attach()) for _ in range(2)]
        other = self.root / "other"
        other.mkdir(mode=0o700)
        unrelated = other / paths[0].name
        unrelated.write_bytes(b"other store")
        self.service.previous_root.symlink_to(other, target_is_directory=True)
        with self.assertLogs("app.conversation.transcription", "WARNING") as logs:
            self.assertEqual(self.client.delete(self.base).status_code, 204)
        self.assertTrue(all("audio-attachments" in warning for warning in logs.output))
        self.assertEqual(unrelated.read_bytes(), b"other store")
        self.assertFalse(any(path.exists() for path in paths))

    def test_sweep_rechecks_private_directory_before_retrying_removal(self):
        other = self.root / "other"
        other.mkdir(mode=0o700)
        unrelated = other / f"{uuid4()}.mp3"
        unrelated.write_bytes(b"other store")
        self.service.audio_root.rename(self.root / "original")
        self.service.audio_root.symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "private directory"):
            self.service.sweep_audio()
        self.assertEqual(unrelated.read_bytes(), b"other store")

    def test_failed_removal_counts_until_next_successful_sweep(self):
        path = self.service.audio_path(str(uuid4()))
        path.write_bytes(b"retired")
        with patch("app.conversation.transcription.LIMITS", LIMITS.model_copy(update={"mp3_total": 1})):
            with patch.object(Path, "unlink", side_effect=PermissionError), self.assertLogs(level="WARNING"):
                with self.assertRaisesRegex(ValueError, "MP3 slots"):
                    self.service.reserve_audio("owner", str(uuid4()))
            self.service.reserve_audio("owner", str(uuid4()))
        self.assertFalse(path.exists())

    @patch("app.conversation.transcription.LIMITS", LIMITS.model_copy(update={"mp3_per_guest": 3}))
    def test_queue_allowance_includes_runtime_of_long_jobs_ahead(self):
        two_hours = 2 * 60 * 60 * 1000
        self.send(self.attach(two_hours))
        self.send(self.attach(two_hours))
        self.send(self.attach())
        jobs = self.store.active_transcriptions()
        self.assertEqual(len(jobs), 3)
        allowance = jobs[-1]["queue_deadline"] - time()
        self.assertGreater(allowance, self.service.run_timeout(two_hours))

    def test_deleted_chat_withdraws_queued_worker_copy(self):
        attachment = self.attach()
        events = self.send(attachment)
        job_id = next(event["job_id"] for event in events if event.get("status") == "accepted")
        asyncio.run(self.service.tick())
        worker = self.service.worker
        self.assertEqual(worker.find(job_id).location, "inbox")
        self.assertEqual(self.other.delete(self.base).status_code, 404)
        asyncio.run(self.service.tick())
        self.assertEqual(worker.find(job_id).location, "inbox")

        self.assertEqual(self.client.delete(self.base).status_code, 204)
        asyncio.run(self.service.tick())
        self.assertFalse(self.service.audio_path(attachment).exists())
        self.assertIsNone(worker.find(job_id))

    def test_deleted_running_job_is_pruned_only_after_worker_finishes(self):
        events = self.send(self.attach())
        job_id = next(event["job_id"] for event in events if event.get("status") == "accepted")
        asyncio.run(self.service.tick())
        queue = self.service.worker.queue
        running = queue / "running" / job_id
        (queue / "inbox" / job_id).rename(running)
        self.assertEqual(self.client.delete(self.base).status_code, 204)

        restarted = Transcriptions(ChatStore(self.store.path), ASRWorker(queue), self.pool)
        asyncio.run(restarted.tick())
        self.assertTrue((running / "input/audio.mp3").exists())
        error = queue / "error" / job_id
        running.rename(error)
        other_job = queue / "error" / "another_worker_job"
        other_job.mkdir()
        asyncio.run(restarted.tick())
        self.assertFalse(error.exists())
        self.assertTrue(other_job.exists())

    def test_adopt_running_and_do_not_resubmit_lost_job(self):
        attachment = self.attach()
        events = self.send(attachment)
        job_id = next(event["job_id"] for event in events if event.get("status") == "accepted")
        worker = self.service.worker
        (worker.queue / "inbox" / f".tmp_{job_id}").mkdir()
        job = worker.submit(job_id, self.service.audio_path(attachment), 2400)
        running = worker.queue / "running" / job_id
        job.path.rename(running)
        asyncio.run(self.service.tick())
        self.assertFalse(job.path.exists())
        self.assertEqual(self.store.active_transcriptions()[0]["state"], "submitted")
        running.rename(self.root / "lost")
        asyncio.run(self.service.tick())
        asyncio.run(self.service.tick())
        self.assertFalse(job.path.exists())
        self.assertEqual(self.client.get(self.base + "/jobs/" + job_id).json()["state"], "failed")

    def test_queue_deadline_withdraws_only_unclaimed_job(self):
        attachment = self.attach()
        events = self.send(attachment)
        job_id = next(event["job_id"] for event in events if event.get("status") == "accepted")
        asyncio.run(self.service.tick())
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE transcription_jobs SET queue_deadline = ?", (time() - 1,))
        asyncio.run(self.service.tick())
        self.assertIsNone(self.service.worker.find(job_id))
        self.assertEqual(self.client.get(self.base + "/jobs/" + job_id).json()["state"], "failed")

    def test_same_attachment_starts_only_one_job(self):
        attachment = self.attach()
        self.send(attachment)
        self.send(attachment)
        self.assertEqual(len(self.client.get(self.base).json()["jobs"]), 1)

    def test_worker_claim_at_queue_deadline_gets_separate_runtime(self):
        attachment = self.attach()
        events = self.send(attachment)
        job_id = next(event["job_id"] for event in events if event.get("status") == "accepted")
        asyncio.run(self.service.tick())
        queue = self.service.worker.queue
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE transcription_jobs SET queue_deadline = ?", (time() - 1,))

        original_withdraw = self.service.worker.withdraw

        def claim_first(id_):
            (queue / "inbox" / id_).rename(queue / "running" / id_)
            return original_withdraw(id_)

        with patch.object(self.service.worker, "withdraw", side_effect=claim_first):
            asyncio.run(self.service.tick())
        asyncio.run(self.service.tick())
        job = self.store.active_transcriptions()[0]
        self.assertEqual(job["state"], "submitted")
        self.assertGreater(job["run_deadline"], time())
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE transcription_jobs SET run_deadline = ?", (time() - 1,))
        asyncio.run(self.service.tick())
        self.assertEqual(self.client.get(self.base + "/jobs/" + job_id).json()["error"], "The transcription timed out.")
        self.assertEqual(self.service.worker.find(job_id).location, "running")

    def test_subtitle_conversion_keeps_lines_and_numbers_spoken(self):
        self.assertEqual(transcript_text(SRT), "The first line.\nA second line.\n42\n")
