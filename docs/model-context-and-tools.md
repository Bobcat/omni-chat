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
  Voice and text with an MP3 get additional search and citation instructions
  that ordinary text lacks. Enabling transcription can expose its tool on
  the first round even without an MP3. The startup checks keep the
  Python pilot and MP3 transcription mutually exclusive.
- A [transcription](../app/conversation/transcription.py) returns a job ID
  and state. The summary appears on the original reply. Each eligible local text
  turn gets fresh system notes for the last three jobs, including up to
  1,000 characters of each available summary.
- [`create_csv`](../app/tools/create_csv.py) takes all cells as arguments.
  OmniChat generates a Python program, validates its output and closes the
  tools for the final answer. The [browser](../static/src/workflows/chat/index.js)
  automatically adds a download after publication and on reload. Today
  `run_python` returns text and execution status. Its scratch files disappear.

## Target history

Build each request from three parts, in order.

1. Render earlier turns in one mode, regardless of which tools ran together.
2. Add the current system context and user message.
3. Append the current turn's complete calls and results as rounds finish.

For the same permissions and mode, a model switch or a restore from SQLite
preserves this history. The UI can still show activity and source links in
all four modes.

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
existing interruption marker and only the committed text of a stopped reply.
For interrupted speech that means the confirmed played segments. Never
replay an unmatched call or invent a result.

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
`[Tools used: bash (failed), run_python (succeeded)]`. Record one outcome
per call. A queued transcription is `accepted`. A completed Bash invocation
can return a nonzero exit code. A label such as `bash (exit 1)` preserves
that distinction.

## One set of tools and instructions

For the same authorized capabilities, offer identical definitions in text,
text with attachments and voice. The fully enabled local set is
`web_search`, `run_python`, `bash` and `transcribe_audio`. A missing input
gets a clear tool error. Use the same base prompt and search instructions
with or without an MP3. Keep usage details in tool descriptions.
Only voice adds guidance on speech and spoken attribution. Cite numbered
search results from the current turn only.

Keep the same limits on attempts, time and tool closure in every mode.
The server checks access at selection and execution. Keep sandbox tools
and uploads on the direct local listener. Preserve the limits, local inference
and session-only storage of [Temporary Chat](temporary-chat-and-limits.md).
Keep the MP3 and Python configurations separate until audio decoding runs
in isolation.
Voice must enforce the same ownership, job and file checks as text before
it can offer those tools.

## Files and notifications

Build a fresh system message for each user turn. Include the clock, the
authorized uploads, which ones arrived with this message and any pending
notification. Keep this snapshot stable through the tool loop. List an empty
set explicitly. The following example assumes all four formats are supported.

```text
Available uploaded files (read-only):
- /input/januari.csv (CSV, 142 KB)
- /input/februari.csv (CSV, 183 KB)
- /input/vergadering.mp3 (MP3, 12.4 MB)
- /input/jaarverslag.pdf (PDF, 2.1 MB)

Newly uploaded with this message:
- /input/februari.csv

Write generated files to /output/.
```

List metadata only. Include a sandbox path only for an accessible mount.
PDF and image support require their own isolated validation. Treat filenames
as untrusted data. Encode them unambiguously and keep instructions separate.
A filename alone can reveal sensitive information. Check which names,
arguments and results may reach a remote model on every model switch.

Keep each validated basename and path stable across calls and turns until
expiry or deletion. Disambiguate duplicates, for example `/input/report (2).csv`.
Resolve paths through the chat's [authorized file records](attachments-design.md).
Keep private storage keyed by file ID. A call such as
`transcribe_audio(file="/input/vergadering.mp3")` uses the same mapping.
Recheck access on every call. Never accept a host path.

### Background transcription

When a summary is ready, append it once to the original assistant text in
both live and restored history, even after intervening turns. Keep one
visible copy in the UI. On the next user turn ask the model once to
mention that the summary is ready. Suggest scrolling up only after intervening
turns. Leave job IDs, status lists and the transcript out of this notice.
The summary remains conversation text even in None.

### Python output and downloads

Python writes a result to `/output/`. Sandbox Pool returns bounded files
alongside execution results. Inspect untrusted output inside isolation.
Preserve file quotas, CSV validation and spreadsheet formula protections.
Only validated files receive a reference in the `run_python` result.

```json
{
  "stdout": "",
  "files": [{"name": "totals.csv", "ref": "file_1", "size_bytes": 4281}]
}
```

The model chooses which downloads to offer, their labels and their placement.

```markdown
[Download the monthly totals](attachment:file_1)
```

Resolve each reference against the originating reply's committed files.
Check ownership before publishing each output with its turn and again on
download. The browser renders only confirmed references. Never turn arbitrary
paths or URLs into downloads. Keep existing link restrictions.
Missing, expired or invented references stay inert. If the model omits
a reference, the UI adds no link, even after reload.
A failed or cancelled run publishes nothing. Keep link markup out of speech.

## Implementation phases

1. **Strict None and removal of the shopping market setting.** Remove
   `retain_in_model_history` and the controller's per-turn retention branch.
   Stop injecting historical job notes. Until phase 3, summaries remain
   visible on the card only.
   Remove the market setting from prompts, configuration, local overrides,
   constructors, tests, evaluations and setup instructions. Compare outgoing
   requests for Python alone and Python plus search, live and restored.
   Only the running loop should contain structured calls and results.
   Verify the removed setting has no remaining references.
2. **Shared tools and prompts.** Use one selection policy and one base prompt.
   Compare the first request for text, text with MP3 and voice under the
   same permissions. Check missing inputs, exhausted budgets and denials
   on public and temporary routes.
3. **Transcript summaries.** Update the original assistant message and send
   the one-time notice. Complete a job after two intervening turns. Reopen
   the chat and check that the summary appears once and the notice does
   not repeat.
4. **Named input files.** Extend the [Sandbox Pool client](../app/upstreams/sandbox/client.py)
   and the separate service together. Replace single-file selection and
   `/input.csv` with the current file list and read-only mounts. Verify two
   same-name uploads, a cross-chat denial and expiry. Send bytes only after
   authenticated admission. Keep the server-side guest ID as the queue key.
   Close the socket on cancellation.
5. **Generic file output.** Deliver the output protocol and model-written
   links together. Remove `create_csv`, its special tool-loop closure and
   automatic output links for new files. Test a valid export, omitted and
   forged links, cancellation, reload and Temporary Chat expiry.
6. **Minimal, Placeholder and Full.** Derive outcomes from calls in order.
   Store the necessary messages for saved chats and keep temporary data in
   bounded session memory. Verify all four examples before and after restore,
   including mixed batches, repeated tools, failures and interruptions.

### Decisions before phase 6

Decide where to select the mode and how long to retain raw tool data in
saved chats. Placeholder can expose whole programs or data in
arguments. Full can also expose file contents in results. Changing the mode
cannot recover discarded data. Never reconstruct missing calls from UI events.
