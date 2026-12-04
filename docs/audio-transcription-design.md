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
| `Deferred(job_id)` | Return an accepted result under the tool call ID so the reply can finish. The loop does not wait for the job to complete. |

Both handlers can be async. The distinction is whether the current reply needs
the finished result. A batch can return both shapes. The loop keeps call IDs,
deadlines and cancellation of active calls. Tool-specific queries, citations
and job status stay outside it. Stopping a reply does not cancel an already
accepted background job.

## Who owns what

- `app/tools/transcribe_audio.py` declares the tool and implements
  `transcribe_audio(attachment_id)`. It validates that the attachment belongs
  to the current guest and chat. The model sees a reference, never the audio
  bytes or a file path. The short model instruction lives in `app/prompts.py`.
- `app/upstreams/asr_worker.py` submits a job, reads its status and fetches the
  result. `asr-worker` supplies phase, percentage and ETA. OmniChat does not
  estimate progress. Use the job state, not the percentage, to decide that a
  job is done or failed.
- OmniChat keeps the attachment, stable job ID and originating turn in its chat
  store. The server follows the job independently of the browser. Refreshing
  or reopening a chat reads that same job. Downloads use the same guest access
  checks as the chat.

On success, convert the worker's SRT to plain text and save the download before
asking the model to summarize. Summarize from the original request and the
transcript, not from whatever turn is active now. If the transcript exceeds
the model's input budget, summarize sections and combine them. Put the result
on the original task card. A failed summary must not remove the download.

## Implementation and tests

1. **Verify the worker path.** On dc1, identify the active worker, its queue and
   how the OmniChat server can reach it. Prefer a dedicated OmniChat queue with
   up to two outstanding jobs, subject to the live pool's batch capacity. Run
   one short MP3 through that route and confirm status updates and SRT output.
   Leave OmniScripta's queue untouched.
2. **Generalize the tool loop.** Run existing web search through the new
   contract before adding transcription. Keep parallel calls, citation order,
   budgets and voice interruption behavior. Add a fake deferred handler to
   test that a mixed batch returns one result per call ID and that an accepted
   job does not hold a reply stream open.
3. **Wire up one file and one job.** Add the MP3 picker, durable job record and
   task card. Persist the job ID before submission and check it before retrying
   an uncertain submit. With a fake worker, test queue, progress, failure,
   refresh and OmniChat restart. Verify that opening another chat or retrying
   a submit does not create a duplicate and that another guest cannot read it.
4. **Finish and test the workflow.** Test SRT-to-text conversion and a failed
   summary with the download still available. Run an opt-in model check for tool
   selection and summary grounding. Then submit three hour-long recordings from
   separate chats. Check queueing, progress, continued chatting, and one
   correctly linked download and summary per job. Measure actual runtime
   against the live pool's timeout. Keep live worker and model checks out of the
   default suite.

Out of scope for the first version are a new ETA algorithm, retry or recovery
of ASR work lost after a worker or pool restart, user-facing job cancellation,
other attachment types, and voice uploads.
