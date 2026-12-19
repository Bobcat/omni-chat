import asyncio
from contextlib import aclosing
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import stat
from time import time

from app import prompts
from app.conversation.instructions import reply_instructions
from app.conversation.store import ChatStore
from app.upstreams.asr.worker import ASRWorker
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.sandbox.client import MAX_AUDIO_BYTES, SandboxPool


SUMMARY_SECTION_CHARS = 6000
log = logging.getLogger(__name__)


def transcript_text(srt: str) -> str:
    lines = []
    for cue in re.split(r"\n[ \t]*\n", srt.strip()):
        _, separator, body = cue.partition("\n")
        timing, _, caption = body.partition("\n")
        if separator and "-->" in timing and caption.strip():
            lines.append(caption.strip())
    return "\n".join(lines) + ("\n" if lines else "")


class Transcriptions:
    def __init__(self, store: ChatStore, worker: ASRWorker, pool: LLMPool, *,
                 sandbox_pool: SandboxPool | None = None, pool_timeout: float = 300):
        self.store = store
        self.worker = worker
        self.pool = pool
        self.sandbox_pool = sandbox_pool
        self.pool_timeout = pool_timeout
        self.audio_root = store.path.parent / "audio-attachments"
        self.audio_root.mkdir(mode=0o700, exist_ok=True)
        self._stop = asyncio.Event()
        self._missing: set[str] = set()

    def audio_path(self, attachment_id: str) -> Path:
        return self.audio_root / f"{attachment_id}.mp3"

    async def inspect_audio(self, path: Path, *, owner: str) -> int:
        if self.sandbox_pool is None:
            raise OSError("MP3 inspection is unavailable")
        deadline = asyncio.get_running_loop().time() + 50
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as audio:
            info = os.fstat(audio.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_AUDIO_BYTES:
                raise OSError("Invalid staged audio")
            return await self.sandbox_pool.inspect_mp3(deadline, audio, info.st_size, fairness_key=owner)

    def queue_timeout(self) -> float:
        active = self.store.active_transcriptions()
        longest_run = max(
            (self.run_timeout(job["duration_ms"]) for job in active),
            default=self.pool_timeout,
        )
        return 120 + longest_run * (len(active) // 2 + 1)

    def run_timeout(self, duration_ms: int) -> float:
        return 120 + max(self.pool_timeout, duration_ms / 8_000)

    async def close(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        summary_task = asyncio.create_task(self._run_summaries())
        try:
            while not self._stop.is_set():
                try:
                    await self.tick()
                except Exception:
                    log.exception("Could not check transcription jobs")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=1)
                except TimeoutError:
                    pass
        finally:
            summary_task.cancel()
            await asyncio.gather(summary_task, return_exceptions=True)

    async def tick(self) -> None:
        for job in self.store.active_transcriptions():
            job_id = job["id"]
            now = time()
            try:
                found = await asyncio.to_thread(self.worker.find, job_id)
                if found is None:
                    if job["state"] == "submitted":
                        if job_id in self._missing:
                            self.store.finish_transcription(job_id, error="The transcription worker lost this job.")
                            self._missing.discard(job_id)
                        else:
                            self._missing.add(job_id)
                    elif now >= job["queue_deadline"]:
                        self.store.finish_transcription(job_id, error="The job could not be queued in time.")
                    else:
                        await asyncio.to_thread(
                            self.worker.submit, job_id, self.audio_path(job["attachment_id"]), job["duration_ms"],
                        )
                        self.store.mark_submitted(job_id)
                    continue

                self._missing.discard(job_id)
                if found.location == "inbox":
                    if now >= job["queue_deadline"] and await asyncio.to_thread(self.worker.withdraw, job_id):
                        self.store.finish_transcription(job_id, error="The job waited too long in the queue.")
                    else:
                        self.store.mark_submitted(job_id)
                elif found.location == "running":
                    run_deadline = job["run_deadline"]
                    if run_deadline is None:
                        try:
                            started = datetime.fromisoformat(found.status.get("started_at") or "").timestamp()
                        except ValueError:
                            started = min(now, found.path.stat().st_mtime)
                        run_deadline = started + self.run_timeout(job["duration_ms"])
                        self.store.mark_submitted(job_id, run_deadline)
                    if now >= run_deadline:
                        self.store.finish_transcription(job_id, error="The transcription timed out.")
                elif found.location == "done" and found.status.get("state") == "done":
                    if job["run_deadline"] is not None and now >= job["run_deadline"]:
                        # A restart can discover a result that actually finished before its deadline.
                        finished = datetime.fromisoformat(found.status["finished_at"]).timestamp()
                        if finished > job["run_deadline"]:
                            self.store.finish_transcription(job_id, error="The transcription timed out.")
                            continue
                    srt = await asyncio.to_thread(self.worker.read_srt, found)
                    self.store.finish_transcription(job_id, transcript=transcript_text(srt))
                else:
                    self.store.finish_transcription(job_id, error="The transcription worker could not finish this job.")
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Could not read or submit transcription %s", job_id, exc_info=True)
                cutoff = job["run_deadline"] or job["queue_deadline"]
                if now >= cutoff:
                    self.store.finish_transcription(job_id, error="The transcription worker could not be reached.")

        # A timed-out job or one from a deleted chat may still be running at the worker.
        active_ids = {job["id"] for job in self.store.active_transcriptions()}
        await asyncio.to_thread(self.worker.prune_inactive, active_ids)

    async def status(self, job: dict) -> dict:
        result = {key: value for key, value in job.items() if key != "transcript"}
        if job["state"] in {"pending", "submitted"}:
            try:
                found = await asyncio.to_thread(self.worker.find, job["id"])
            except (OSError, ValueError):
                found = None
            if found is None and job["state"] == "submitted":
                result["message"] = "Waiting for a status update…"
            elif found is None or found.location == "inbox":
                result["phase"] = "queued"
            else:
                for public, worker_field in (
                    ("phase", "phase"), ("progress", "asr_progress"),
                    ("eta_remaining_s", "asr_eta_remaining_s"), ("message", "message"),
                ):
                    if worker_field in found.status:
                        result[public] = found.status[worker_field]
                if isinstance(result.get("message"), str):
                    result["message"] = result["message"].partition(" || eta:")[0]
        return result

    async def _run_summaries(self) -> None:
        while True:
            job = self.store.next_transcript_to_summarize()
            if job is None:
                await asyncio.sleep(1)
                continue
            try:
                summary = await self._summarize(job) if job["transcript"].strip() else "No speech was detected."
            except (PoolError, TimeoutError):
                log.warning("Could not summarize transcription %s", job["id"], exc_info=True)
                summary = None
            self.store.finish_transcription_summary(job["id"], summary)

    async def _summarize(self, job: dict) -> str:
        async def summarize(text: str) -> str:
            messages = [{"role": "user", "content": prompts.DEFAULT_TRANSCRIPT_SUMMARY_REQUEST.format(
                user_text=job["user_text"][:1000], transcript=text,
            )}]
            parts = []
            async with asyncio.timeout(90), aclosing(self.pool.stream_reply(
                messages, model=job["model"],
                instructions=reply_instructions(additional=prompts.DEFAULT_TRANSCRIPT_SUMMARY),
                allow_remote=self.pool.is_remote_chat_model(job["model"]),
            )) as events:
                async for part in events:
                    if isinstance(part, dict) and part.get("type") in ("reasoning_delta", "model_reasoning"):
                        continue
                    if not isinstance(part, str):
                        raise PoolError("Unexpected tool call while summarizing a transcript.")
                    parts.append(part)
            result = "".join(parts).strip()
            if not result:
                raise PoolError("The model returned an empty summary.")
            return result

        material = job["transcript"]
        while len(material) > SUMMARY_SECTION_CHARS:
            sections = []
            for start in range(0, len(material), SUMMARY_SECTION_CHARS):
                sections.append((await summarize(material[start:start + SUMMARY_SECTION_CHARS]))[:1000])
            material = "\n\n".join(sections)
        return await summarize(material)
