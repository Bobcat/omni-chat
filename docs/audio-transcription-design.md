# Audio transcription in OmniChat

Status: proposed

Attach one MP3 in a text chat and ask for a transcript. OmniChat shows the
queue and progress, then offers a `.txt` download and a short summary. You can
reload the chat or send another message while the job runs.

## The tool contract

The [current tool loop](multi-tool-turns-design.md) handles web search directly.
Replace that coupling with registered tool handlers and two result shapes.

| Handler result | What the tool loop does |
| --- | --- |
| `Completed(result)` | Return the result under the tool call ID and let the model continue. Web search finishes this way within the reply budget. |
| `Deferred(job_id)` | Return an accepted result as soon as the job is saved in OmniChat. The reply can finish without waiting for the worker. |

Both handlers can be async. A mixed batch returns one result per call ID in
call order. The loop owns round deadlines and cancellation of active calls.
Each registered tool owns its per-reply availability, instructions and budget.
Search also owns query handling and citation numbering. Exhausting the search
budget must not count against or withdraw the audio tool.

## Who owns what

- `app/tools/transcribe_audio.py` declares `transcribe_audio(attachment_id)`.
  Offer it only on a text turn with an audio attachment. The model sees the
  attachment ID, never the bytes or a path. The instruction lives in `app/prompts.py`.
- The handler validates guest and chat ownership. In one database transaction,
  it saves the user turn, attachment link and pending job with a stable `job_id`
  and `turn_id`. Repeated calls for the same attachment return the existing job
  and its status. The handler does not copy audio to the worker queue.
- A server-owned runner drives jobs through `app/upstreams/asr_worker.py`.
  The upstream submits jobs, reads `status.json` and fetches SRT files. The
  worker owns phase, percentage and ETA. The browser polls job status outside
  the reply stream. Upload, status and download all require chat ownership.

Persistent guest chats and stable turn IDs are prerequisites. Accepting a job
makes its turn durable even if the reply stops, fails or returns no text.
Keep any partial reply on that same turn. Stopping the reply does not cancel
the job. Reopening the chat shows the same card and does not submit again.

## Job lifecycle

Resume `pending` and `submitted` jobs after an OmniChat restart. Give each job
a stored deadline based on the queue wait allowance, audio duration and pool
limits. A flat progress bar by itself is not a failure.

- **`pending`** — one server runner owns submission for each job. Before
  publishing, even on the first attempt after restart, check the stable ID in
  `inbox`, `running`, `done` and `error`. Adopt an existing job in any of those
  directories. If only a partial `.tmp_<id>` remains and no submit is active,
  remove it and publish from the saved attachment using the same ID. Publish
  by atomic rename so the worker cannot claim a partial upload.
- **`submitted`** — track the existing worker job. Fail on a reported error
  or a confirmed missing job. Never resubmit a lost or timed-out job.
- **`completed`** — save the transcript in the recorded chat, then offer the
  download. Worker status, not its progress percentage, determines whether
  transcription succeeded.
- **`failed`** — keep the card and explain what failed, including if either
  active state reached its deadline. A local timeout does not claim that
  the worker stopped. Late results do not change a terminal card.

Convert SRT to plain text and save the download before starting the summary.
Use the model selected when the job was accepted and the original request.
If that model was DeepSeek, the summary sends the transcript sections to the
DeepSeek API, even after a later model switch. For long transcripts, use a
fixed section budget that fits all supported models and combine the section
summaries. Store the
summary on the original card. If the summary fails, keep the download.
When the original turn is included in a later model request, project the
attachment ID, latest job status and saved summary into that context. Do not
rewrite the stored user text or include the full transcript by default.

## Implementation and tests

1. **Verify the worker path.** On dc1, identify the active worker, its queue and
   how the OmniChat server can reach it. Prefer a dedicated OmniChat queue with
   up to two outstanding jobs, subject to the live pool's batch capacity.
   Submit one short MP3 with `track_pending_status`, `predictive_progress`
   and `download_srt`. Verify status and SRT retrieval. Leave OmniScripta's queue
   untouched.
2. **Generalize the tool loop.** Run existing web search through the new
   contract before adding transcription. Keep parallel calls, citation order,
   budgets and voice interruption. Test four searches plus a fake deferred
   call in one batch. Check result order, independent budgets and reply closure.
3. **Wire up one file and one job.** After persistent guest chats land, add
   the MP3 picker, task card and a status endpoint at
   `GET /api/chats/{chat_id}/jobs/{job_id}`. Probe duration with `ffprobe`,
   reject unreadable audio, and pass `duration_ms` to the worker. With a fake
   worker, test stop and a failed final round after acceptance, repeated tool
   calls, a partial submit, a job already claimed, a missing or stuck job,
   reload and app restart. Check that retries do not duplicate jobs and another
   guest cannot upload to the chat or read its status or files.
4. **Finish and test the workflow.** Test SRT-to-text conversion and a failed
   summary with the download still available. Run an opt-in model check for tool
   selection and summary grounding. Then submit three hour-long recordings from
   separate chats. Check queueing, progress, continued chatting, and one
   correctly linked download and summary per job. Compare one short OmniScripta
   job and one OmniChat voice turn with and without the batch load. In a separate
   run, stop only the test worker mid-job and verify that the job ends as failed
   by its deadline. Keep live worker and model checks opt-in.

Out of scope for the first version are a new ETA algorithm, retry or recovery
of ASR work lost after a worker or pool restart, user-facing job cancellation,
other attachment types, and voice uploads.
