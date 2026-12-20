"""Opt-in test of real MP3 jobs against an isolated OmniChat instance."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import quote

import httpx


def run_recording(url: str, recording: Path, timeout: float, require_progress: bool) -> None:
    with httpx.Client(base_url=url, headers={"Origin": url}, timeout=120) as client:
        response = client.post("/api/conversations")
        response.raise_for_status()
        # httpx does not send Secure cookies to loopback HTTP as browsers do.
        if url.startswith("http://127.0.0.1:"):
            key = "__Host-omnichat-guest"
            client.headers["Cookie"] = f"{key}={client.cookies[key]}"
        chat = f"/api/conversations/{response.json()['id']}"
        with recording.open("rb") as audio:
            response = client.post(chat + "/attachments", headers={"X-Upload-Name": quote(recording.name, safe="")}, content=audio)
        response.raise_for_status()
        attachment = response.json()["id"]
        response = client.post(chat + "/messages", json={
            "text": "Transcribe this MP3 into a downloadable file and give me a short summary.",
            "attachment_id": attachment,
        })
        response.raise_for_status()
        events = [json.loads(line) for line in response.text.splitlines()]
        jobs = {event["job_id"] for event in events if event.get("status") == "accepted"}
        if len(jobs) != 1 or events[-1]["type"] != "done":
            raise RuntimeError(f"{recording.name}: expected one accepted job and a completed reply: {events}")
        job = next(iter(jobs))
        job_url = f"{chat}/jobs/{job}"
        started = monotonic()
        last_phase = None
        saw_estimate = False
        while monotonic() - started < timeout:
            response = client.get(job_url)
            response.raise_for_status()
            status = response.json()
            phase = (status["state"], status.get("phase"))
            if phase != last_phase:
                print(f"{recording.name} +{monotonic() - started:.1f}s: {phase}", flush=True)
                last_phase = phase
            saw_estimate |= isinstance(status.get("progress"), (int, float)) and 0 < status["progress"] < 1
            if status["state"] == "failed" or status["summary_failed"]:
                raise RuntimeError(f"{recording.name}: {status['error'] or 'Summary failed'}")
            if status["state"] == "completed" and status["summary"]:
                break
            sleep(1)
        else:
            raise RuntimeError(f"{recording.name}: timed out awaiting transcript and summary")
        download = client.get(job_url + "/download")
        download.raise_for_status()
        assert download.text.strip() and "attachment" in download.headers["Content-Disposition"]
        reopened = client.get(chat).json()
        assert len(reopened["jobs"]) == 1 and reopened["jobs"][0]["id"] == job
        assert reopened["jobs"][0]["turn_id"] == reopened["turns"][0]["id"]
        if require_progress and not saw_estimate:
            raise RuntimeError(f"{recording.name}: the worker never returned an intermediate progress estimate")
        print(f"{recording.name}: transcript and summary saved; intermediate estimate={saw_estimate}", flush=True)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8006")
    parser.add_argument("--timeout", type=float, default=900)
    parser.add_argument("--require-progress", action="store_true", help="Require an intermediate estimate for each recording")
    parser.add_argument("recordings", nargs="+", type=Path)
    options = parser.parse_args()
    if not 1 <= len(options.recordings) <= 3:
        parser.error("supply one to three MP3 recordings")
    if any(not path.is_file() or path.suffix.lower() != ".mp3" for path in options.recordings):
        parser.error("every recording must be an existing MP3 file")
    with ThreadPoolExecutor(max_workers=len(options.recordings)) as executor:
        jobs = [executor.submit(run_recording, options.url.rstrip("/"), path, options.timeout, options.require_progress)
                for path in options.recordings]
        for job in jobs:
            job.result()


if __name__ == "__main__":
    main()
