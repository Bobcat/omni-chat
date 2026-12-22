# Model context, tools and files in OmniChat

Proposed design. The baseline is `1dd019d` on `main`.

A user asks OmniChat to calculate a total and then asks how it got the answer.
With Python alone and no CSV, the next request includes the program and
its output. Add a web search to the same turn and both disappear from the
next request. Restart OmniChat and both disappear in either case.

Use one history mode for all earlier turns. Start with **None**. Keep the
**full exchange within the current turn** in every mode. A turn starts with
one user message. A round is one model request within that turn.

## What OmniChat sends today

The [controller](../app/conversation/controller.py) starts with conversation
history, then adds a system message with the clock and turn notes, followed by
the new user message. The [LLM client](../app/upstreams/llm/client.py) sends
instructions and tool definitions separately. For models that cannot preserve
the position of system messages, it moves their text into the instructions.

After each batch the controller appends the assistant's text and structured
calls, then one JSON result per call in call order. Later rounds see every
earlier batch in the turn. Results include any output limits or errors the
tool reported. For remote models the client can also return reasoning needed
to continue the loop. Reasoning never carries over to the next user turn.

### History at the next user message

| Calls in one completed turn | Live model history today | After restoring a saved chat |
| --- | --- | --- |
| No calls | Conversation text | Conversation text |
| Python, Bash or both, without a selected CSV | Text, calls and results | Conversation text |
| Python or Bash with a selected CSV, even if the program never opens it | Conversation text | Conversation text |
| Web search, CSV creation or audio transcription, alone or mixed with other tools | Conversation text | Conversation text |

Conversation text includes visible assistant text between calls. Every call
must opt in to retention. A preparation error drops tool history for that turn.
An execution error after successful preparation can remain in history.

[SQLite](../app/conversation/store.py) records text, model, interruption,
file links and tool activity. Activity lets the UI show sources and status.
It cannot reconstruct the original calls and results. A browser refresh can
reuse a live server conversation. A server restart rebuilds it from SQLite.

### Other differences between turns

- [Text chat](../app/main.py) and [Temporary Chat](../app/conversation/temporary.py)
  select a sole CSV upload when input is enabled. Several uploads require
  an explicit file ID. The API accepts an existing CSV, including a generated
  one. The browser offers downloads but no picker for past files.
  Python and Bash receive the selected file as `/input.csv`.
- [Live voice](../app/conversation/live_voice.py) offers only web search.
  Voice and text with an MP3 get extra clock, search and citation instructions.
  If configured, they also get a default country for shopping searches.
  Ordinary text gets the clock value without those instructions.
  Enabling transcription can expose its tool on the first round even without
  an MP3. The startup checks keep the Python pilot and MP3 transcription
  mutually exclusive.
- A [transcription](../app/conversation/transcription.py) returns a job ID
  and state. The background worker uses the model from the turn that
  accepted the job. If that model is remote, the provider receives the
  full transcript, in sections for long recordings. Switching models later
  does not change where the worker sends it.
  The summary appears on the original reply. Each eligible local text turn
  gets system notes for the last three jobs, including up to 1,000 characters
  of each available summary.
- [`create_csv`](../app/tools/create_csv.py) takes all cells as arguments.
  OmniChat generates a Python program, validates its output and closes the
  tools for the final answer. The [browser](../static/src/workflows/chat/index.js)
  automatically adds a download after publication and on reload. Today
  `run_python` returns text and execution status. Its scratch files disappear.

## Target history

Use one history renderer for live and restored chats. At the start of each
turn, take a snapshot of committed turns, the selected mode and the target
model's permissions. Build each request from three parts, in order.

1. Render earlier turns in one mode, regardless of which tools ran together.
2. Add the current system context and user message.
3. Append the current turn's complete calls and results as rounds finish.

Keep the first two parts fixed throughout the loop. Rebuild them after a
model switch or a restore from SQLite. The same inputs produce the same
messages. The UI can show activity and source links in all four modes.

| Mode | Assistant history | Structured tool history |
| --- | --- | --- |
| **Full** | Keep the original text, call IDs, names, arguments and round boundaries. | Keep every matching result as sent to the model. |
| **Placeholder** | Same as Full, including complete scripts and other arguments. | Replace each result body with a short status under its original call ID. |
| **Minimal** | Join the visible text and prefix it with one line listing calls and outcomes in order. | Omit structured calls and results. |
| **None** | Keep only the visible conversation text. | Omit calls, results and tool summaries. |

All modes preserve the user message. A turn without calls needs no prefix.
Keep repeated calls in Minimal. Never include old clock messages, raw
reasoning, diagnostic traces or UI activity events in the history. Full can
include diagnostics that were part of an actual tool result. Preserve the
original call order even when tools finish out of order.

### Remote models

A direct local connection to OmniChat can still use a remote model. Apply
these limits when building each turn, including the first after a switch.

- Cap earlier turns at **Minimal** for a remote model. **None** stays None.
  This excludes stored programs, arguments and result bodies from tool
  history. Switching models leaves the stored turns intact.
- For remote models, expose only stable aliases such as `/by-id/file-1.csv`
  in both upload lists and in the sandbox. Omit sizes and original names
  from remote file metadata. Do not mount the named input directory.
- Check access to files and summaries for the new target. Switching models
  grants no additional access. Temporary Chat stays local.

Use a local model for background summaries, independent of the chat model.
Default to `locked_model` when configured. At startup, disable summarization
if no model is configured or the selected model appears in `remote_chat_models`.
Verify local inference and set `allow_remote` to `false` for every section
and the final summary, including for previously queued jobs.

On a temporary outage or timeout, keep the summary pending and retry locally
with increasing delays. Set a fixed deadline on the first failure and save
it with the job so a restart cannot extend it. When the deadline expires,
mark the summary unavailable. Never retry remotely.

These limits do not redact conversation text, including authorized summaries,
or the active tool loop. A name mentioned in a reply or file contents printed
by Python can still reach the provider.

### The same turn in four modes

The user asks “I have 100 batches of 10 rows. How many rows in total?”
Each example shows what follows that user message in the next request.

**Full**

```json
[
  {
    "role": "assistant",
    "content": "",
    "tool_calls": [{
      "id": "c1",
      "type": "function",
      "function": {
        "name": "run_python",
        "arguments": "{\"code\":\"print(100 * 10)\"}"
      }
    }]
  },
  {"role": "tool", "tool_call_id": "c1", "content": "{\"stdout\":\"1000\\n\"}"},
  {"role": "assistant", "content": "There are 1,000 rows."}
]
```

**Placeholder** keeps the two assistant messages above. Only the tool
message changes.

```json
{"role": "tool", "tool_call_id": "c1", "content": "[Tool succeeded. Result omitted.]"}
```

**Minimal**

```json
{"role": "assistant", "content": "[Tools used: run_python (succeeded)]\n\nThere are 1,000 rows."}
```

**None**

```json
{"role": "assistant", "content": "There are 1,000 rows."}
```

If Bash failed first, Minimal starts with
`[Tools used: bash (failed), run_python (succeeded)]`. Placeholder and Minimal
use the same outcomes. Use `succeeded` or `failed` for ordinary results,
`accepted` for a queued transcription, `exit N` for a completed Bash command
with nonzero exit status and `cancelled` for an explicit cancellation result.
Record the outcome as a structured field when each call finishes. Never
infer it from error text.

### Interrupted turns

Skip turns that abort before commit, including timeouts. Keep a transcription
turn already committed on acceptance.

If the user stops, commit an interrupted turn when it has visible text or
at least one tool result. Skip it if it has neither. For speech, count only
confirmed playback. Keep calls with matching results in call order. Drop
batches without pairs and preserve any visible text. Never infer cancellation
from a missing result.

End an interrupted turn with an assistant message. Append `[Reply interrupted]`
to its text or use the marker alone if there is no final text. Leave tool
results untouched.

For example, Python succeeds, Bash returns a cancellation and search has
no result when the user stops. Full and Placeholder keep the Python and
Bash pairs followed by the assistant marker. Minimal prefixes the marker
with `[Tools used: run_python (succeeded), bash (cancelled)]` and a blank
line. None contains only the marker after the user message.

## One set of tools and instructions

For the same authorized capabilities, offer identical definitions in text,
text with attachments and voice. Once audio decoding runs in isolation,
the full local set can include `web_search`, `run_python`, `bash` and
`transcribe_audio` together. A missing input gets a clear tool error.
Use the same base prompt and search instructions with or without an MP3.
Keep usage details in tool descriptions.
Only voice adds guidance on speech and spoken attribution.

Today [search](../app/tools/web_search.py) restarts numbering at 1 per reply.
Before enabling Full, assign source numbers across the chat. Store each
number with the source title and URL. After restore, resume above the highest
saved number. Use the same numbers in results and in the UI. Allow citations
only to sources returned in the current turn.

Keep the same limits on attempts, time and tool closure in every mode.
The server checks access at selection and execution. Keep sandbox tools
and uploads on the direct local listener. Preserve the limits, local inference
and session-only storage of [Temporary Chat](temporary-chat-and-limits.md).
Until audio isolation is in place, keep the MP3 and Python configurations
separate. Voice must enforce the same ownership, job and file checks as
text before it can offer those tools.

## Files and notifications

Build a fresh system message for each user turn. Include the clock, the
authorized uploads, which ones arrived with this message and any pending
notification. List an empty set explicitly. This future local example assumes
isolated audio decoding and support for all four formats.

```text
Available uploaded files (read-only):
Each row names one file. List just one directory to avoid counting files twice.
- /input/januari.csv (CSV, 142 KB) = /by-id/file-1.csv
- /input/februari.csv (CSV, 183 KB) = /by-id/file-2.csv
- /input/vergadering.mp3 (MP3, 12.4 MB) = /by-id/file-3.mp3
- /input/jaarverslag.pdf (PDF, 2.1 MB) = /by-id/file-4.pdf

Newly uploaded with this message:
- /input/februari.csv

Write generated files to /output/.
```

List metadata only. Include a sandbox path only for an accessible mount.
PDF and image support require their own isolated validation. Treat filenames
as untrusted data. Encode them unambiguously and keep instructions separate.

At upload, assign a stable path under `/by-id/` for every model. Expose it
as a read-only regular file or bind mount. Never make it a symlink to the
original name. Only local models get a second read-only path under `/input/`
with the validated basename. Both paths refer to the same file. Transfer
and count it once. A script can still open `/by-id/file-1.csv` after a
switch back to a local model. Generated outputs are never mounted as inputs.

Store both paths in the chat's [authorized file records](attachments-design.md).
Reserve them for the life of the chat. If `report.csv` expires, a new upload
gets `/input/report (2).csv` and a fresh alias. Never renumber surviving files
or let an old path resolve to another file.

Keep private storage keyed by file ID. Resolve only the paths exposed for
this turn, including for `transcribe_audio(file="/input/vergadering.mp3")`.
Recheck access on every call. Never accept a host path.

### Background transcription

Use the same eligibility checks for summaries and notices in text and voice.
Require chat ownership, the direct local listener and enabled transcription.
Reading a summary grants no permission to start a new job.

At turn start, read the completed summary from its job and append it once
to the original assistant reply in the rendered history.
Use the same job and turn link after restore. The summary is conversation
text even in None. Show it once in the UI. If a job finishes mid-loop,
build new messages on the next turn. Never mutate the running turn's snapshot.

In the first eligible turn that includes the summary, ask the model to
mention that it is ready. Suggest scrolling up only after intervening turns.
Leave job IDs, status lists and the transcript out of the notice.
Record the delivering turn's ID on the job in the same transaction as the
uninterrupted reply that received the notice. For voice, wait for confirmed
playback. A job reservation or saved partial reply never counts as delivery.
After failure, cancellation or interruption, retry on the next eligible turn.

### Python output and downloads

Python writes a result to `/output/`. Sandbox Pool returns bounded files
alongside execution results. Inspect untrusted output inside isolation.
Preserve file quotas, CSV validation and spreadsheet formula protections.
Reserve quota while staging output. Give each validated file an opaque
reference unique within the chat and return it in the `run_python` result.

```json
{
  "stdout": "",
  "files": [{"name": "totals.csv", "ref": "f_7Qm2gbYd", "size_bytes": 4281}]
}
```

The model chooses which downloads to offer, their labels and their placement.

```markdown
[Download the monthly totals](attachment:f_7Qm2gbYd)
```

Commit a successful reply and its linked files together. Until then,
streamed links stay inert. A failed, cancelled or interrupted reply publishes
nothing, even when saved with a complete link. Discard all unpublished files
and release their quota. At startup, sweep any uncommitted files and
reservations left by a crash. Check ownership at publication and again on
download.

Resolve links only against the originating reply's committed files.
A reference copied into a later reply stays inert, as do expired or invented
references. The browser adds no links of its own, even after reload. Keep
existing link restrictions. Never turn arbitrary paths or URLs into downloads.

For voice, speak the link label and keep the markup in the displayed reply.
Map each speech segment to its span in that reply. Commit the display text
through the last segment confirmed as played. This preserves the complete
link when playback finishes. An interrupted reply still publishes nothing.

## Implementation phases

1. **Strict None and removal of the shopping market setting.** Render committed
   conversation text for live and restored chats. Remove `retain_in_model_history`
   and the controller's per-turn retention branch. Replace job notes with
   summaries in the original assistant replies in the same release. Ask
   about action items in text and voice after a job finishes mid-turn and
   after restore. Verify denial for other owners and the public listener.
   Check Python alone and Python plus search.
   Only the running loop should contain structured calls and results.
   Remove the market setting from prompts, configuration, local overrides,
   constructors, tests, evaluations and setup instructions. Verify that no
   references remain.

   Restrict background summaries to local inference. Queue a long recording
   with a remote chat model, then switch models. Check that every section
   and the final summary use local inference, including after a restart.
   Test recovery before the retry deadline, expiry across a restart and a
   remote model configured by mistake. Verify zero remote requests from
   the worker.
2. **Shared tools and prompts.** Use one selection policy and one base prompt.
   Compare the first request for text, text with MP3 and voice under the
   same permissions. Check missing inputs, exhausted budgets and denials
   on public and temporary routes.
3. **One-time notification.** Add the notice and record delivery on the job.
   Complete a job after two intervening turns. Test cancellation before
   commit and a saved reply containing only the interruption marker.
   Verify that the next eligible turn gets the notice in both cases.
   After delivery, reopen the chat and verify one copy of the summary and
   no repeat notice.
4. **Named input files.** Deploy file-list support in Sandbox Pool first.
   Then update the [client](../app/upstreams/sandbox/client.py) and the
   single-CSV rule in [AGENTS.md](../AGENTS.md). Replace automatic and explicit
   CSV selection and `/input.csv` with the upload list and read-only mounts.
   If the service lacks support, disable file tools and send no bytes.
   Never fall back to the old path.

   Derive the CSV limit per Python or Bash run from `csv_uploads_per_guest`
   × `csv_upload_bytes` (**10 MiB** with the current settings). Check Sandbox
   Pool capacity at startup and again at each admission. If the pool was
   unavailable at startup, enable input only after a successful check.
   Enforce the limit on both sides before transfer. Reject an oversized set
   as a whole. Revisit the bound before mounting other formats. Send bytes
   only after authenticated admission. Keep the server-side guest ID as the
   queue key. Close the socket on cancellation.

   Test duplicates, expiry and re-upload, cross-chat denial, incompatible
   service limits after reconnection and exclusion of generated files.
   Switch from local to remote. Verify that neither `ls -la /by-id` nor
   `readlink /by-id/file-1.csv` reveals the original name. Switch back and
   rerun a script that uses the alias. Verify it reads the same file.
5. **Generic file output.** Deliver the output protocol and model-written
   links together. Remove `create_csv`, its special tool-loop closure and
   automatic output links for new files. Test two exports and a copied old
   link, forged and omitted links, cancellation and Temporary Chat expiry.
   Stop after a complete link streams. Verify that the link stays inert on
   reload and that a restart during staging releases the reserved quota.
   Play a voice reply with a link to the end and check the download. Stop
   playback after the label but before the reply ends and verify no file
   is published.
6. **Minimal, Placeholder and Full.** Store outcomes and the required tool
   messages separately from conversation text. Delete them with the chat.
   Keep temporary data in bounded session memory. Verify the four examples
   and the interrupted batch live and after restore. Test repeated tools,
   failures and a switch to a remote model. Test a `failed` result whose
   error text contains “cancelled” and a `cancelled` result with different
   wording. Search, restart and search again. Verify that numbering resumes
   above the highest saved number and earlier sources cannot be cited as
   current results.

### Decisions before phase 6

Decide where to select the mode and how long to retain raw tool data in
saved chats. Placeholder can expose whole programs or data in arguments.
Full can also expose file contents in results. Apply the remote limit even
when the chat retains richer history. Changing the mode cannot recover
discarded data. Never reconstruct missing calls from UI events.

## Lines of code by phase

After each phase is approved or merged, with or without external review,
record the totals and the corresponding commit hashes. Count Python in
`app/` and `sandbox_pool/` and JavaScript in `static/src/`. Exclude tests,
generated code, blank lines and comment-only lines.

| Phase | Backend LOC | Frontend LOC | Sandbox LOC | Commit hashes |
| --- | ---: | ---: | ---: | --- |
| 0. Baseline | 4,539 | 2,718 | 1,618 | [OmniChat `5c8ff18`](https://github.com/Bobcat/omni-chat/commit/5c8ff18f28dc98e6d067d5d829dbd2623e735768) · [Sandbox Pool `f45cae9`](https://github.com/Bobcat/sandbox-pool/commit/f45cae91fcdb1d3261eeae9ceffa015f2070535f) |
| 1. Strict None and shopping market removal | | | | |
| 2. Shared tools and prompts | | | | |
| 3. One-time notification | | | | |
| 4. Named input files | | | | |
| 5. Generic file output | | | | |
| 6. Minimal, Placeholder and Full | | | | |
