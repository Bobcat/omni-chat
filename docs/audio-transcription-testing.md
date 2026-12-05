# Test audio transcription

Set `OMNICHAT_TRANSCRIPTION_QUEUE` to the absolute path of a dedicated
`asr-worker` queue that OmniChat can read and write. The feature is off if the
variable is unset. Run one OmniChat process for that queue and use two
outstanding jobs on the worker. Do not point OmniChat at OmniScripta's queue.

Use a worker that reports `asr_progress` and `asr_eta_remaining_s`. On dc2,
the permanent worker at `caf068e` uses
`/home/gunnar/projects/asr-worker-dev/data/jobs/omnichat_worker`. An isolated
OmniChat instance passed the browser and long-recording checks against that
worker. The normal OmniChat instance still needs the queue setting.

OmniChat needs `ffprobe`. It accepts one MP3 per message, up to 128 MiB and
two hours. Set `OMNICHAT_TRANSCRIPTION_POOL_TIMEOUT_S` if the pool's normal
request timeout is not 300 seconds.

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
