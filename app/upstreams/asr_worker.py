from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil


@dataclass(frozen=True)
class WorkerJob:
    location: str
    path: Path
    status: dict


class ASRWorker:
    def __init__(self, queue: Path):
        self.queue = queue
        for state in ("inbox", "running", "done", "error"):
            (queue / state).mkdir(mode=0o700, parents=True, exist_ok=True)

    def find(self, job_id: str) -> WorkerJob | None:
        for location in ("inbox", "running", "done", "error"):
            path = self.queue / location / job_id
            try:
                status = json.loads((path / "status.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            return WorkerJob(location, path, status)
        return None

    def submit(self, job_id: str, audio: Path, duration_ms: int) -> WorkerJob:
        if existing := self.find(job_id):
            return existing
        inbox = self.queue / "inbox"
        partial = inbox / f".tmp_{job_id}"
        if partial.exists():
            shutil.rmtree(partial)
        partial.mkdir(mode=0o700)
        (partial / "input").mkdir()
        shutil.copyfile(audio, partial / "input/audio.mp3")
        config = {
            "job_id": job_id,
            "input": {"audio_relpath": "input/audio.mp3", "duration_ms": duration_ms},
            "request": {"request_id": job_id, "priority": "normal", "speaker_mode": "none", "align_enabled": False},
            "outputs": {"srt_relpath": "artifacts/output.srt"},
            "worker_features": {
                "write_status_json": True, "track_pending_status": True,
                "predictive_progress": True, "download_srt": True,
            },
        }
        status = {"job_id": job_id, "state": "queued"}
        (partial / "job.json").write_text(json.dumps(config), encoding="utf-8")
        (partial / "status.json").write_text(json.dumps(status), encoding="utf-8")
        path = inbox / job_id
        partial.rename(path)
        return WorkerJob("inbox", path, status)

    def withdraw(self, job_id: str) -> bool:
        withdrawn = self.queue / f".withdrawn_{job_id}"
        try:
            (self.queue / "inbox" / job_id).rename(withdrawn)
        except FileNotFoundError:
            return False
        shutil.rmtree(withdrawn, ignore_errors=True)
        return True

    def prune_inactive(self, active_ids: set[str]) -> None:
        # The worker owns running jobs. Remove their copies only after they move to done/error.
        for location in ("inbox", "done", "error"):
            for path in (self.queue / location).iterdir():
                job_id = path.name.removeprefix(".tmp_") if location == "inbox" else path.name
                if job_id in active_ids or not re.fullmatch(r"omnichat_[0-9a-f]{32}", job_id):
                    continue
                if location == "inbox" and path.name == job_id:
                    self.withdraw(job_id)
                else:
                    try:
                        shutil.rmtree(path)
                    except FileNotFoundError:
                        pass

    @staticmethod
    def read_srt(job: WorkerJob) -> str:
        return (job.path / "artifacts/output.srt").read_text(encoding="utf-8-sig")
