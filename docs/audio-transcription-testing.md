# Test audio transcription

Set `OMNICHAT_TRANSCRIPTION_QUEUE` to the absolute path of a dedicated
`asr-worker` queue that OmniChat can read and write. The feature is off if the
variable is unset. Dedicate each queue to one OmniChat process and one chat
database. OmniChat prunes jobs missing from that database, so sharing a
queue can remove another instance's jobs. Keep OmniScripta's queue separate.
Allow two outstanding jobs on the worker.

Use a worker that reports `asr_progress` and `asr_eta_remaining_s`. On dc2,
the permanent worker at `caf068e` uses
`/home/gunnar/projects/asr-worker-dev/data/jobs/omnichat_worker`. An isolated
OmniChat instance passed the browser and long-recording checks against that
worker. The normal OmniChat instance still needs the queue setting.

Sandbox Pool runs `ffprobe`. The defaults allow one MP3 per message, up to
128 MiB and two hours. Set `limits.transcription_pool_timeout_s` in
`config/local.json` if the pool uses a timeout other than 300 seconds.

## MP3 inputs on upgrade

Each chat database now has its own private `<database>.audio` directory.
When transcription starts, OmniChat moves only inputs for outstanding work
from `audio-attachments` into that directory. A conflicting file or unsafe
directory stops startup. OmniChat sweeps only the new directory and retries
failed removals there on the next sweep.

Existing completed and failed jobs keep their previous recordings until
chat deletion. New jobs release the input when they finish or fail.
Unused uploads expire by file modification time, including unused inputs
from before the upgrade. Check outstanding work before rolling back because
older versions look in the previous directory. Saved transcripts and
summaries remain attached to their chats.

Check `audio-attachments` once during the upgrade and whenever OmniChat logs
a manual cleanup warning for that directory. Chat deletion can succeed
while an old recording remains on disk.

1. Stop all instances that write to the shared directory or its databases.
2. Compare each `<uuid>.mp3` with `SELECT id FROM audio_attachments` in
   every database that used the directory, including completed jobs.
3. Remove only regular files confirmed to have no reference in any database.
   If a database is unavailable or ownership is uncertain, leave the files in place.

## Verification

Run the default suite for tests with a simulated worker and model. To verify
the live route, start an isolated app and worker and run the opt-in check.
One recording tests the basic workflow. Pass three recordings to submit them
concurrently in separate guest chats. Use `--require-progress` for longer
recordings if every job must report an intermediate estimate.

```bash
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python tests/evals/eval_audio_transcription.py \
  --url http://127.0.0.1:8006 first.mp3 second.mp3 third.mp3
```
