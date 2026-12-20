import asyncio
from contextlib import aclosing
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import stat
from time import monotonic, time
from uuid import UUID

from app import prompts
from app.config import LIMITS
from app.conversation.instructions import reply_instructions
from app.conversation.store import ChatStore
from app.upstreams.asr.worker import ASRWorker
from app.upstreams.llm.client import LLMPool, PoolError
from app.upstreams.sandbox.client import MAX_AUDIO_BYTES, SandboxPool


SUMMARY_SECTION_CHARS = LIMITS.summary_section_chars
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
                 sandbox_pool: SandboxPool | None = None, pool_timeout: float = LIMITS.transcription_pool_timeout_s):
        self.store = store
        self.worker = worker
        self.pool = pool
        self.sandbox_pool = sandbox_pool
        self.pool_timeout = pool_timeout
        # The store lock covers one database. Never sweep a directory shared
        # with other databases in the same parent.
        self.audio_root = store.path.with_name(store.path.name + ".audio")
        self.audio_root.mkdir(mode=0o700, exist_ok=True)
        self.pending_audio: dict[str, str] = {}
        self._check_directory(self.audio_root)
        # Move only outstanding work. Previously completed recordings retain
        # their original lifetime, ending when the owner deletes the chat.
        self.previous_root = store.path.parent / "audio-attachments"
        if self.previous_root.exists():
            self._check_directory(self.previous_root)
            for identity in store.audio_inputs():
                target = self.audio_path(identity)
                source = self.previous_root / target.name
                if os.path.lexists(source):
                    if not stat.S_ISREG(source.lstat().st_mode) or os.path.lexists(target):
                        raise RuntimeError("Cannot safely migrate the audio input.")
                    source.rename(target)
        self.sweep_audio()
        self._stop = asyncio.Event()
        self._missing: set[str] = set()

    @staticmethod
    def _check_directory(path: Path) -> None:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise RuntimeError("Audio inputs require a private directory owned by OmniChat.")

    def audio_path(self, attachment_id: str) -> Path:
        return self.audio_root / f"{UUID(attachment_id)}.mp3"

    def remove_audio(self, attachment_id: str) -> None:
        name = self.audio_path(attachment_id).name
        for directory, warning in (
            (self.audio_root, "Could not remove MP3 from <database>.audio. The next sweep will retry."),
            (self.previous_root, "Could not remove MP3 from audio-attachments. Manual cleanup required."),
        ):
            try:
                self._check_directory(directory)
                (directory / name).unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            except (OSError, RuntimeError):
                log.warning(warning)

    def sweep_audio(self) -> dict[str, str | None]:
        self._check_directory(self.audio_root)
        inputs = self.store.audio_inputs()
        cutoff = time() - LIMITS.mp3_unclaimed_s
        usage: dict[str, str | None] = dict(self.pending_audio)
        for identity, (owner, state) in inputs.items():
            if state is None:
                try:
                    stale = self.audio_path(identity).lstat().st_mtime <= cutoff
                except FileNotFoundError:
                    stale = True
                if stale and self.store.discard_unclaimed_audio(identity):
                    continue
            usage[identity] = owner
        for path in self.audio_root.iterdir():
            if path.suffix != ".mp3" or path.stem in usage:
                continue
            try:
                if self.audio_path(path.stem) != path:
                    continue
            except ValueError:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # A failed deletion still occupies a physical slot. Retry on the next sweep.
                usage[path.stem] = None
                log.warning("Could not remove a retired MP3 input")
        self._next_sweep = monotonic() + LIMITS.mp3_sweep_s
        return usage

    def reserve_audio(self, owner: str, attachment_id: str) -> None:
        usage = self.sweep_audio()
        if sum(uid == owner for uid in usage.values()) >= LIMITS.mp3_per_guest:
            raise ValueError(f"You have {LIMITS.mp3_per_guest} MP3 uploads in use. "
                             "Wait for transcription to finish or delete a chat with an unused MP3.")
        if len(usage) >= LIMITS.mp3_total:
            raise ValueError(f"All {LIMITS.mp3_total} MP3 slots are in use. Try again after a transcription finishes.")
        self.pending_audio[attachment_id] = owner

    async def inspect_audio(self, path: Path, *, owner: str) -> int:
        if self.sandbox_pool is None:
            raise OSError("MP3 inspection is unavailable")
        deadline = asyncio.get_running_loop().time() + LIMITS.mp3_inspection_timeout_s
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
        return LIMITS.transcription_margin_s + longest_run * (len(active) // LIMITS.transcription_parallel_jobs + 1)

    def run_timeout(self, duration_ms: int) -> float:
        return LIMITS.transcription_margin_s + max(self.pool_timeout, duration_ms / (1000 * LIMITS.transcription_speed))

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
        jobs = self.store.active_transcriptions()
        for job in jobs:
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
        if monotonic() >= self._next_sweep or any(job["id"] not in active_ids for job in jobs):
            self.sweep_audio()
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
                user_text=job["user_text"][:LIMITS.summary_excerpt_chars], transcript=text, words=LIMITS.summary_words,
            )}]
            parts = []
            async with asyncio.timeout(LIMITS.summary_timeout_s), aclosing(self.pool.stream_reply(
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
                sections.append((await summarize(material[start:start + SUMMARY_SECTION_CHARS]))[:LIMITS.summary_excerpt_chars])
            material = "\n\n".join(sections)
        return await summarize(material)
