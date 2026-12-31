# Chat storage and the chat.json format

OmniChat stores each exchange once, including tool calls and results.
The context mode controls how much of that record goes into the next
model request. Switch from **None** to **Full** halfway through a chat
and the earlier tool exchanges are still available.

A **turn** starts with a user message. A **round** is one model call and
the tools it requests. One turn can take several rounds.

```text
SQLite (saved chat) / session memory (Temporary Chat)
                         │
                      ChatTurn
                         │
                         ├── Model request   Earlier turns in the selected mode
                         │                   + the full active loop
                         ├── Chat view       Visible text, tools, sources and status
                         ├── Turn inspector  One complete turn
                         └── chat.json       All recorded turns in order
```

The turn inspector will read a single `turns[i]` object. A chat export
will use the whole document. Both work independently of the experiment
that gives Python and Bash a read-only `/chat.json`.

## Design

### One record per turn

Start with an empty SQLite database and an empty chat files directory.
Create the complete schema directly. The application and its tests
support only this schema. Keep schema detection, migrations and alternate
readers out of the code. Normal startup never clears the store.

| Stored data | Purpose |
| --- | --- |
| Guests and chats | Ownership, expiry, chat title and selected model |
| Turns | Chat ID, ordered turn ID, request ID and one JSON record per saved turn |
| Reply attempts | Which request IDs are claimed and how to recover a send that left no turn |
| Pending file deletions | Finish removing a deleted chat's directory after a restart |

Keep owner and database keys outside the turn content. Store the user
message once, followed by each assistant message and its matching tool
results. Build the visible answer by joining the assistant text with
paragraph breaks. A model switch leaves recorded turns intact.

The [conversation layer](../app/conversation/model.py) owns `ChatTurn`.
[SQLite](../app/conversation/store.py) stores a regular chat.
[Temporary Chat](../app/conversation/temporary.py) holds the same records
in session memory. Both use the same request builder and JSON writer.

### The chat.json format

`chat.json` is a UTF-8 JSON object with a `turns` array in conversation
order. Generate it on demand from the chat records. Each element uses
the same fields whether requested alone or as part of the chat.

Write `chat.json` and `turn.json` with `indent=1` and `ensure_ascii=False`.
A search with `grep` can then match a question or filename on its own
line, including words such as “één”. A single long string can still
exceed the sandbox output limit. SQLite can keep compact JSON.

This example condenses the formatting. The mode is None. The record contains
the Python program from round 1, its result and the answer from round 2.

```json
{
  "turns": [
    {
      "created_at": "2026-12-25T14:32:18+01:00",
      "uploads": [],
      "model": "muse-glimmer-1.5-30b-nvfp4-vllm-serve",
      "mode": "none",
      "thinking": "high",
      "status": "completed",
      "messages": [
        {"role": "user", "content": "Calculate 100 times 10 with Python."},
        {
          "role": "assistant",
          "content": "I'll calculate it.",
          "tool_calls": [
            {
              "id": "c1",
              "type": "function",
              "function": {"name": "run_python", "arguments": "{\"code\":\"print(100 * 10)\"}"}
            }
          ]
        },
        {"role": "tool", "tool_call_id": "c1", "content": "{\"stdout\": \"1000\\n\"}"},
        {"role": "assistant", "content": "The result is 1,000."}
      ],
      "rounds": [
        {
          "number": 1,
          "status": "completed",
          "assistant_message": 1,
          "finish_reason": "tool_calls",
          "metrics": {"engine_prompt_tokens": 721, "engine_output_tokens": 47, "pool_total_wall_ms": 612.5},
          "reasoning": {"original_bytes": 11, "head": "Use Python.", "tail": ""},
          "tools": [
            {
              "call_id": "c1", "name": "run_python", "outcome": "succeeded",
              "truncated": false, "files": "unchanged", "wait_ms": 142, "run_ms": 823
            }
          ]
        },
        {"number": 2, "status": "completed", "assistant_message": 3, "finish_reason": "stop"}
      ],
      "reasoning_truncated": false
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `created_at` | Server time at the start of this turn in ISO 8601 format with its UTC offset. The turn clock uses the same timestamp. |
| `uploads` | Validated input filenames attached to this message, in order, or `[]`. A later replacement leaves the name in this record. The record keeps no file versions. |
| `model`, `mode`, `thinking` | Model and context mode at the start of the turn, plus the resolved `reasoning_effort` or `thinking` value sent to LLM Pool when known. |
| `placeholder_from`, `full_from`, `context_window` | Auto's zero-based boundaries after the index and after selective Placeholder, plus the window if known. |
| `transcript_access` | The saved chat's preference at the start of this turn. Older turns and Temporary Chat omit it. |
| `status`, `error_code` | Turn outcome and any safe error code, such as `timeout` or `context_limit_exceeded`. |
| `messages` | Messages in LLM Pool's `POST /v1/responses` format. LLM Pool translates them for each provider. Keep arguments and results as strings, including any shortening applied by the tool. |
| `rounds` | One entry per model call, numbered from 1. `assistant_message` is a zero-based index into `messages`. Omit the index if the round produced no message. |
| `rounds[].status` | A finished round is `completed`, `interrupted`, `timeout`, `context_limit_exceeded` on a retried rejection, or `failed`. |
| `rounds[].transcript` | The [snapshot decision](chat-inspector.md#transcript-availability-in-each-round) before this model call. Only `available` includes the exact UTF-8 byte count. It means the file was ready. A tool may never have read it. Missing data stays unknown. |
| `rounds[].finish_reason` | LLM Pool’s reported `stop`, `length`, `tool_calls` or `cancelled` value. Omit other or missing values. A completed round can reach the output limit during an answer or a tool request. |
| `rounds[].discarded_tool` | Name of a tool cut off by the output limit, or `unknown` if the pool could not identify it. No calls in that batch ran. A later round may retry. |
| `rounds[].tools` | One entry per requested call in model order. Each has `call_id` and `name`. Record `outcome`, `truncated`, `files`, `wait_ms` and `run_ms` when known. |
| `rounds[].prior_reasoning_omitted` | Auto records `true` when the request omitted earlier reasoning. The size estimate must avoid subtracting it twice. |
| `rounds[].header_tokens` | Auto's estimate for instructions, tool definitions, clock and notices. |
| `rounds[].metrics` | Available token counts, context window, timings and token rate under LLM Pool’s field names. Omit missing measurements. |
| `rounds[].reasoning` | The retained reasoning for this round, with its original byte count. |
| `reasoning_truncated` | True if the retention limit removed reasoning anywhere in this turn. |

Match each call to its result and tool row by round number and call ID.
OmniChat rejects a repeated ID within a turn. If a later round reuses
an ID, show its rejected call separately from the earlier result.
Keep unfinished calls visible without inventing results. A failed round
can contain reasoning even when it produced no assistant message.

Include failed and interrupted turns. Exclude guest credentials,
database and request IDs, system instructions, generated clock and
upload notices, raw provider errors, developer traces and file contents
stored outside the conversation. Tool results and messages can
themselves quote files.

### Tool outcomes and timing

Stream progress to the browser. Keep `waiting` and `started` out of the
record. Turn and round `status` describe the reply and model call.
Derive each final tool row from `outcome` both live and on reload.

| Tool outcome | Final row |
| --- | --- |
| `succeeded` | Done |
| `exit N` | Done with the Bash exit code |
| `failed` | Failed |
| `cancelled` | Cancelled |
| No outcome when the turn ends | Interrupted |

Set `truncated` for both shortened output and a program stopped at its
output limit. Shortening alone leaves the outcome unchanged. A forced
stop at the limit counts as `failed` in the row, the failure count and
Minimal. Set `unknown` to true for an unrecognized tool in a rejected
batch so Minimal can use `unknown_tool`.

Keep the effective web search `query` with the call. It includes the
language and any date filter OmniChat applied. Read the validated search
arguments from `messages`. Preserve a safe error message for failed
calls even when the model received no result.

Use one `ChatTurn` method to read sources from matched `web_search`
results in `messages`. Return only `number`, `title` and `url` for each
source. Keep summaries in the tool result. A search error or an empty
result contributes no sources.

Use that method for both the browser and `Conversation.next_source`.
Start at 1 in a chat without sources. Otherwise use the highest source
number across all recorded turns plus one, including failed and
interrupted turns in every context mode.

Measure elapsed time with a monotonic clock inside each tool. Parallel
calls can finish before the controller collects their results.

| Tool | `wait_ms` | `run_ms` |
| --- | --- | --- |
| Python and Bash | From the start of the task to Sandbox Pool admission, including the chat lock and file loading | From admission through transfer, execution, cleanup and saving any output |
| Web search | Omit | From the start of the search to its return or failure |

Omit unmeasured intervals. A call that fails before admission can have
a wait time only. Sandbox Pool’s own `queue_ms` and `execution_ms` cover
different intervals.

### Model context

Each saved chat's **History mode** setting controls what OmniChat sends
automatically from earlier turns. The server's `tool_history_mode`
(default **None**) applies to Temporary Chat and provides the starting
value for new chats unless the browser has a saved preference. Changing
it leaves existing chats alone. See [which values apply](chat-inspector.md#which-values-apply).
The mode changes the request. The stored messages stay intact.

Text and voice use the same rules, including after a restart or model
switch. [Auto](automatic-history-compaction.md#what-auto-keeps) starts
in Full. It can shorten older results and replace older exchanges with a
[question index](automatic-history-compaction.md#index-and-removal). Check file access each round.
Keep existing addresses when the file tools close. In that case the model
can still see earlier excerpts but cannot read the file again.

| Mode | Assistant text from earlier turns | Tool calls and results sent automatically |
| --- | --- | --- |
| Auto (compaction) | Keep round boundaries after the index | Index or omit turns before `placeholder_from`. Replace results over 500 UTF-8 bytes until `full_from`. Keep the rest in Full. |
| Full | Keep round boundaries | Original calls, arguments and matching result bodies |
| Placeholder | Keep round boundaries | Original calls and arguments, with a status placeholder under each result's call ID |
| Minimal | Prefix the visible answer with the ordered tool outcomes | None |
| None | Visible answer only | None |

For the example above, Minimal prefixes the answer with
`[Tools used: run_python (succeeded)]` and a blank line. Keep repeated
calls in order. A turn without tools needs no prefix. Generate the
prefix, placeholders and interruption marker only when building a request.

**The active loop always runs in Full.** Add the clock, any notice of
new uploads and the current question once. Append each assistant message
and its tool results to the working list. Keep the clock and upload
notice stable. Keep tool definitions and instructions as budgets expire.
Add remaining calls and the closing notice only to live tool results.
Use the target model's [reasoning policy](tool-loop-reasoning.md).
Never inject stored reasoning from earlier turns into the message list.

The controller builds requests directly from the in-memory records.
It never uses the sandbox copy to reconstruct history. The
[pool client](../app/upstreams/llm/client.py) handles ordered system
messages and per-request settings.

#### Example after compaction

Suppose Auto starts the third turn with `full_from = 1` and a snapshot.

| Turn position | Model request | `chat.json` |
| --- | --- | --- |
| 0 | A label for a large result and the original 48-byte result | Both original results |
| 1 | Full | Original messages and retained reasoning |
| 2 | Current question and full working context | Current question and completed rounds at the snapshot boundary |

### Reasoning

Keep up to **64 KiB of UTF-8 reasoning text per user turn** across all
rounds, including the final round. The cap applies to storage and
`chat.json`. It leaves live display, generation limits and the reasoning
used in the active loop unchanged. Send no limit notice to the model.

Use the streamed text, including partial text on failure. When no
fragments arrived, use any reasoning supplied at completion. Count
each piece once. Bound the retained copy while streaming.

- Through 65,536 bytes, preserve the entire text, even when a character
  crosses the midpoint.
- Above the cap, keep the first 32 KiB and last 32 KiB of the turn.
  Move cut points inward to complete UTF-8 characters.
- For each round with reasoning, store `original_bytes` and the retained
  `head` and `tail` strings. Put an intact round in `head`. The gap between
  `head` and `tail` is the original byte count minus the retained bytes.
  A whole round can fall inside the gap. Set `reasoning_truncated` to
  `true` if any bytes were omitted.

For five rounds with 10, 20, 30, 20 and 10 KiB of ASCII reasoning,
keep 10, 20, 4, 20 and 10 KiB. Round three keeps its first and last
2 KiB with a 26 KiB gap. A consumer can show the gap without inserting
an omission marker into the model's text.

In 126 single-turn trials with thinking enabled, the median was 1,203
characters and the maximum was 11,875. All fit even at four bytes per
character. Longer PDF trials recorded only tokens and are excluded.
At 10,000 turns the reasoning cap alone allows 625 MiB. Eight code
calls per turn at the 8 KiB code limit, 16 KiB of stdout and 4 KiB of stderr
each could add about 2.14 GiB. Both figures exclude search results,
JSON escaping and database overhead.

### Completing, stopping and failing

| Status | Chat and `chat.json` | Automatic history for the next turn |
| --- | --- | --- |
| `completed` | Keep the answer and tool records | Apply the selected mode |
| `interrupted` | Keep the retained work and mark it stopped | Apply the mode and append the interruption marker |
| `failed` | Keep the question, available partial work and safe error code | Omit the entire turn, including the question |

When a completed turn’s final round ends with `length` after visible
answer text, show a short output-limit notice below the answer. Derive
it from that round on completion, recovery and reload. For spoken audio,
wait for playback confirmation. Keep the notice out of the answer,
copied text, stored record and model history.

A failed or timed-out tool can lead to a completed turn if the model
recovers. When a timeout ends the reply, record `error_code` as `timeout`.
If any assistant text or tool outcome survives, mark the turn
`interrupted` so the user can ask to continue. For audio, decide after
applying playback acknowledgements. With no retained work, mark the
turn `failed` and restore the draft.

On a context rejection before any output, Auto can retry that model
call once with shorter earlier history. Keep completed work and deadlines.
Record both attempts as separate rounds. If the rejection ends the turn,
mark it failed. Only a snapshot made available for another omission can
expose that failed turn to the model later.

Replay only calls with matching outcomes and results. In Auto, Full and
Placeholder, join adjacent assistant text within a turn wherever no
replayable tool pair separates the rounds. A stop before any visible
answer or tool outcome leaves no turn.

Record file publication separately from the tool's exit status. Report
a change only after the file store confirms that output paths or contents
changed. Python can save output before failing. Quotas can reject output
from a successful run. Check all started calls, including a later one
that finished while OmniChat waited for an earlier result. If publication
is uncertain, say that files may have changed.

Only the playback finalizer saves a spoken reply with audio. On
completion, stop or model failure, keep the words acknowledged as played
in each round and the results of tools that already ran. Ignore late
playback events. If speech synthesis fails, keep the visible text.
A complete text answer can still count as completed. Settle playback
even when saving fails so a typed send can proceed.

### Recovery and retries

Reject invalid or unauthorized requests before creating a turn. For
browser sends, identify the attempt by chat and request ID. Check
ownership and claim the ID before tools can run. Reserve space for its
terminal state. Reject a duplicate of an active or recorded attempt.
Save the turn and settle the claim together while the chat exists and
the caller owns it.

A recovery request can overtake a POST waiting for model validation.
Resolve the original ID before offering a retry. Keep claims in SQLite
for saved chats and in session memory for Temporary Chat. After taking
the database lock at startup, mark unfinished claims from the previous
process as unconfirmed.

| Recovery state | Browser behavior |
| --- | --- |
| Saved outcome | Show that turn once, including any failure. |
| Deleted turn | Refresh the chat. Explain that file changes remain. Leave the draft alone. |
| Still running | Wait for that attempt. |
| Confirmed unstarted | Restore the draft only once a late POST with that ID cannot start. |
| Stopped before any text or outcome | Restore the draft once the attempt ends. Warn if files may have changed. |
| Ended without saving the turn | Report the unsaved reply and known or possible file changes, including on reconnect. |
| Unknown ID after restart or other uncertainty | Show “Unconfirmed”. Never resend automatically or assume no file changed. |

[Deleting the last turn](chat-inspector.md#delete-the-last-turn) clears
its JSON record. The row keeps both IDs reserved. Omit empty records
from the conversation and snapshots. A late POST cannot reclaim the ID.

Use the same code to rebuild tool rows after a disconnect and when
reopening a chat. Replace each row with its saved display details.
Use the final tool rows when voice playback ends or the user interrupts
a spoken turn without speech synthesis. A later call can finish while
an earlier one is still waiting. Applying the same turn
twice must leave one copy of each search, source and error.

When restoring a draft, keep its uploaded filenames. Retry with a new
request ID and reuse those uploads. A failed turn contributes no question
to automatic history. An interrupted turn remains in history even if the
user repeats the question. Never deduplicate by text.

A full disk, expired session or crash can prevent recording the failure
itself. Never turn a failed save into a confirmed empty stop. Published
files survive a stopped or failed reply. A late save cannot revive a
deleted chat.

### Read-only /chat.json in the sandbox

The server setting `sandbox_chat_json` enables the mount for authorized
Python and Bash calls. It defaults to `false` in `config/settings.json`.
Enable it at rollout through `config/local.json`. Saved chats also require
[permission](chat-inspector.md#which-values-apply) from the chat settings.
[Check availability](chat-inspector.md#transcript-availability-in-each-round)
before each model call. Only prepare a snapshot if earlier history omits
messages or tool details and an offered tool can read it. Full never
mounts the file.

When available, the file contains the entire recorded conversation.
Include failed turns, original tool results and retained reasoning.
The question and completed rounds of the active turn appear in one
final entry with `status` set to `in_progress`. A retry can make the
file available for the first time partway through a turn.

Stop encoding as soon as the UTF-8 snapshot exceeds **8 MiB** (8,388,608 bytes).
Encode the completed history once per user turn in a worker thread.
In each round, combine that prefix with the latest active turn. Count
all formatting bytes toward the limit. Reuse the same snapshot for all authorized calls in
that batch. Release the snapshot when the round ends and the prefix
when the turn ends. Keep the prefix within the same 8 MiB bound.

```mermaid
sequenceDiagram
    participant H as OmniChat
    participant M as Model
    participant S as Sandbox
    H->>M: Round 1 with the new question
    M-->>H: Request Python and Bash
    H->>S: Python sees prior turns and the question
    S-->>H: Python result
    H->>S: Bash sees the same chat.json
    S-->>H: Bash result
    H->>M: Round 2 includes both results
    M-->>H: Request Python again
    H->>S: Python now sees round 1 in chat.json
    S-->>H: Python result
    H->>M: Round 3 includes the second Python result
    M-->>H: Final answer
```

All calls in one batch see identical JSON. A call never sees its own
arguments or another result from the same batch in that file. The
[chat file lock](persistent-chat-filesystem.md#concurrent-tool-calls)
still protects each call's input and output trees. Bash in round 1 can
already see an output file saved by Python in round 1.

#### System prompt

Add exactly this text to the file instructions in
[app/prompts.py](../app/prompts.py) when the snapshot is available to
the sandbox tools offered in that round. Use the same text for voice
and text chats.

```text
/chat.json contains the recorded conversation, including details
omitted from this request. It may include reasoning and failed turns.
Positions start at zero. A tool message's content is JSON text. Decode it
with json.loads before reading stdout. Print only the relevant excerpt.
```

Omit the instructions and lookup addresses when the file is unavailable.
If file tools close, keep the previous prompt prefix and skip the snapshot.
Show the reason in the Inspector.

#### Transfer and isolation

Mount `/chat.json` read-only for the lifetime of an authorized call.
Keep it separate from `/input/chat.json`, `/output/`, download routes
and permanent storage. Discard the mount with the sandbox.

Reserve the 8 MiB separately from the
[64 MiB allowance](persistent-chat-filesystem.md#storage-and-transfer-limits)
for input and output. The pool's 160 MiB staging area has about
15.5 MiB left after two maximum transfers, the program and the control
reserve. Include the snapshot length in the admission check. Never
trim the JSON or evict user files to make it fit.

Recheck ownership under the chat lock. Declare presence and byte length
at admission. Send bytes only after the authenticated pool confirms
admission and volatile storage. Reject a protocol mismatch.

### Retention and access

Apply the [guest expiry and deletion rules](persistent-chat-filesystem.md#retention-and-privacy)
to complete turns and attempts. Changing the context mode leaves them
intact. Delete them with the chat.

Return the same turn ID in the live outcome and on reload. Ordinary
chat and recovery responses carry visible text, status, safe errors,
file notices and visible tool details. Only the current turn’s sources
can label its citations. Keep stored programs, raw results and reasoning
out of these responses.

**Sandbox access.** In every mode, an enabled tool can read earlier
programs, results, reasoning and failed turns. A model can return
excerpts through a tool or copy the file to `/output/`. Disabling the
experiment stops future mounts. It leaves copies in chat files intact.

**Model access.** Public and temporary chats use local models only.
Remote models are available only in regular chats on the direct local
listener.

**Public storage.** File quotas do not bound SQLite. Before deploying
with public access enabled, confirm the guest budget for complete turns
and request IDs across saved chats. The proposed starting point is
64 MiB per public guest. Include failed turns, reasoning, tool data and
metadata. Allow for SQLite overhead separately. Update **Privacy & data**
and its notice version to reflect the configured budget, retention and
tool access. Show limits only where they apply.

**Temporary Chat.** Keep the guest and tab-key checks. Keep session
data off disk and clear it when the session ends. Count messages,
arguments, results and metadata once against the 4 MiB
conversation budget. Charge streamed reasoning once even when retention
keeps less. Count completion-only reasoning once. If a result or the
terminal record cannot fit, report an unsaved limit error. Keep any
published files and their status. Never save a partial turn.

### Separate projects

- **Chat export** will let the owner download `chat.json`.
- **Turn inspector** will request one turn on demand. Check ownership,
  prevent caching and render content as inert text. Use the same JSON
  object as `turns[i]`, without transferring the rest of the chat.
  Offer it for download as `turn.json`.
- **Live request inspector** will use the existing local developer trace
  for regular text chats. Offer `trace.json` for a single turn, with the
  actual instructions, messages, tools and settings sent to LLM Pool
  per round and the responses OmniChat received. Provider-side
  transformations happen downstream. Keep the trace out of SQLite
  and `chat.json`. It is unavailable after reload.
- **Context mode selector** will let the user choose the mode for the
  next turn.
- **Compaction** will manage how much earlier history fits in a model
  request.

These projects have their own design and review. None is required to
run the sandbox experiment.

## Implementation phases

**First deployment.** Wait until phase 2b has passed review and merged.
With OmniChat stopped, provision an empty database and matching empty
chat file tree once, outside application startup.

### 1. Store ordered turns and build model context

Implement the schema and `ChatTurn` for saved and temporary chats.
Store tool arguments and results in every mode from the first write.
Build text and voice requests from the same ordered messages. Include
the start time, attached filenames, turn status, recovery, file notices
and the public storage notice.

Test all modes, None → Full → None, restart and model switches. Check
mixed batches, unfinished calls, failed tools followed by success,
timeouts before and after useful work, early Stop, playback cleanup
and failed saves. Check that the timestamp matches the turn clock and
that upload names survive reload without replaying the upload notice.
Race a late POST with recovery. Test duplicate IDs, disconnects, expiry,
deletion and restart during a tool call. Verify live and restored IDs,
file notices, retry attachments and the absence of duplicate questions.

### 2. Complete tool and reasoning records

Capture per-round reasoning, thinking settings and available usage
and timing details. Verify that every completed tool exchange survives
storage, including errors and shortened results. Keep the same schema.
Recheck public and temporary budgets with the complete records.

Test streamed and completion-only reasoning, the exact byte limit,
multibyte characters, gaps across rounds and a failed final stream.
Compare model requests before and after retention. Check a temporary
session that fills during finalization or after a parallel call has
published a file.

### 2b. Store final tool outcomes and timings

Remove `rounds[].activity` from saved and temporary turns. Keep live
progress events. Build the browser’s final tool rows from `tools` and
the matching messages. Replace event replay on recovery. Measure
[tool timings](#tool-outcomes-and-timing) in OmniChat. Record the model’s
`finish_reason` separately from the tool outcomes. Sandbox Pool needs
no changes.

Disconnect before and after each live event. Compare recovery, reload
and the uninterrupted reply, including source labels, errors and file
notices. Test reused call IDs across rounds, calls that never start,
Stop, shortened output, a program stopped at the output limit and a
nonzero Bash exit. Finish parallel searches in reverse order and check
each duration. After a search returns source 1, fail the reply and
reopen the chat. The next search must start at 2. Check that browser
source lists omit summaries. Recheck both storage budgets and verify
that model requests stay unchanged.

### 3. Serialize chat.json and test its use

See [the phase 3 experiments](chat-json-experiments.md) for the questions,
results, controls for unnecessary lookups and commands to repeat the tests.

Write one turn or the whole chat from the same records. Compare a
single turn with its element in the complete JSON after reload and
in Temporary Chat. Check all statuses, source numbers, truncation,
missing measurements and call IDs. Verify that changing the context
mode leaves prior JSON records unchanged. Check that internal fields
never appear. Check UTF-8 search results and measure serialization
near 8 MiB, including the time spent on the event loop. Verify that
later rounds reuse the completed history. This phase needs no browser
endpoint.

Use a test script and about ten synthetic chats. Give each task a
checkable answer that depends on a previous tool result absent from
the visible conversation. Start each run with the same chat and files.
Keep model settings and budgets fixed across three conditions.

| Earlier turns in the model request | File available to Python and Bash |
| --- | --- |
| None | No |
| None | Yes, at `/input/.chat/chat.json` |
| Full | No |

Use the existing read-only input directory for the trial. Include the
directory entry before the file in the transfer. Keep the fixtures
within the existing file quota. Change only the path in the file
instructions. Give no hints in the task. This test needs no change
to Sandbox Pool.

Include a question about the first turn of a long chat. In a separate
run with the file available, explicitly ask the model to consult it.
Report spontaneous and requested use separately. Keep the system
prompt neutral in both runs.

Compare correct answers and output tokens first. Record file use,
input tokens, tool calls and elapsed time. Keep the fixtures so we
can repeat the comparison with future models. These results establish
a baseline for phase 4.

### 4. Deploy the read-only sandbox mount

Add the switch, prompt and read-only `/chat.json` mount for both tools.
Verify that the prompt matches file availability at exactly 8 MiB
and one byte over. Check that each eligible round encodes at most once.
Compare bytes inside both sandboxes across rounds, parallel calls and
chat modes. In None, verify that a tool can read a previous result that
the model request omitted.

Test disabled access, a full user filesystem, a write attempt, an upload
named `chat.json`, two guests with identical filenames, expiry,
cancellation and a protocol mismatch. Repeat the phase 3 comparison
with the dedicated mount.

#### Rollout and checks

OmniChat and Sandbox Pool both require `volatile-v2`, even with the
mount disabled. The header uses `chat_size` in bytes. Zero means absent.
The chat bytes follow the program and file records on the same socket.

1. Pause new jobs and drain the pool. Check that the v2 client gets
   `not_admitted: invalid` from the old pool before sending content.
2. Install the matching Sandbox Pool launcher. Run its live checks
   before restoring application traffic. Both profiles must read
   `/chat.json` beside a full-size upload named `chat.json` and reject
   writes. Check that a later job without a chat sees no mount.
3. From the new OmniChat checkout run
   `PYTHONPATH=. python tests/evals/check_chat_mount.py`. It uses
   synthetic chats and fixed calls with no model requests. It compares
   what both tools read with the bytes sent in two batches per mode.
   Repeat the [model experiments](chat-json-experiments.md#repeat-the-experiment)
   with the new mount. Keep those results separate from phase 3.
4. Before starting the new app, follow the empty-database cutover and
   confirm the public retention budget. Set `sandbox_chat_json` to
   `true` in `config/local.json` for rollout. Check the privacy notice,
   saved chats and Temporary Chat. Resume traffic after verification.

To stop providing the mount, disable the setting and restart OmniChat.
A protocol rollback requires both matching versions with traffic paused.

### Pull requests and reviews

Review this design before implementation. Start each phase on a
dedicated branch from `main`. Open a PR and request review before
merging. For a Sandbox Pool change, link both PRs and review the
client and service together. Include the deployment order and a check
for version mismatch.

Use [the review workflow](../AGENTS.md#review-files). Pin the base,
target commit and PR link. Ask for concrete findings by severity and
architecture suggestions separately. Resolve blockers and review the
updated commits. After approval, record the code totals and hashes below
before merging. Verify the merged totals before starting the next phase.

## Lines of code by phase

Use the [filesystem project's counting rules](persistent-chat-filesystem.md#lines-of-code-by-phase).
Count tracked Python under `app/` and `sandbox_pool/` and JavaScript under
`static/src/`. Exclude tests, generated code including `tts_pb2.py`,
`static/src/vendor/`, blank lines and comment-only lines.

### Estimated changes

Each range is the **net change** from the preceding phase. Keep these
estimates fixed. As a component or phase approaches its upper estimate,
review the diff together. Identify what grew, which requirements account
for it and whether we can simplify the implementation. Preserve safety
checks even when they take more code than expected.

| Phase | Backend Δ | Frontend Δ | Sandbox Δ | Total Δ |
| --- | ---: | ---: | ---: | ---: |
| 1. Ordered turns and model context | +170 to +230 | +40 to +75 | 0 | +210 to +305 |
| 2. Complete tool and reasoning records | +65 to +110 | 0 | 0 | +65 to +110 |
| 2b. Final tool outcomes and timings | −5 to +20 | −20 to +10 | 0 | −25 to +30 |
| 3. Serialize and test `chat.json` | +10 to +30 | 0 | 0 | +10 to +30 |
| 4. Read-only sandbox mount | +45 to +85 | 0 to +10 | +30 to +60 | +75 to +155 |
| **All phases** | **+285 to +475** | **+20 to +95** | **+30 to +60** | **+335 to +630** |

The original estimate was +360 to +600 LOC before phase 2b. Phase 2b
adds timing and removes event storage and replay.

Recovery, voice and file notices account for much of phase 1. Phase 2
adds bounded reasoning and round metadata. Phase 3 assumes the stored
turn already has the right shape. Its test script is excluded from LOC.
Phase 4 reuses the authenticated socket and sandbox lifecycle.

### Measured totals

After approval, record each total with its actual change in parentheses.
Link the last reviewed code commit for both repositories, even when
Sandbox Pool is unchanged. Keep the baseline fixed. Note unrelated
changes separately so they do not count against a phase's estimate.

| Phase | Backend LOC | Frontend LOC | Sandbox LOC | Total LOC | Commit hashes |
| --- | ---: | ---: | ---: | ---: | --- |
| 0. Baseline | 3,824 | 2,659 | 1,801 | 8,284 | [OmniChat `99e1b1f`](https://github.com/Bobcat/omni-chat/commit/99e1b1ff0ea5a3c3fe1d86cebd9f18ae5ae12eaa) · [Sandbox Pool `de35c39`](https://github.com/Bobcat/sandbox-pool/commit/de35c394ac79736ac820f739ffcc1a90b1d31721) |
| 1. Ordered turns and model context | 4,023 (+199) | 2,708 (+49) | 1,801 (0) | 8,532 (+248) | [OmniChat `cbc94ce`](https://github.com/Bobcat/omni-chat/commit/cbc94ce584dc10cc146a795b872f6e1b3ecd1c73) · [Sandbox Pool `de35c39`](https://github.com/Bobcat/sandbox-pool/commit/de35c394ac79736ac820f739ffcc1a90b1d31721) |
| 2. Complete tool and reasoning records | 4,097 (+74) | 2,708 (0) | 1,801 (0) | 8,606 (+74) | [OmniChat `f040047`](https://github.com/Bobcat/omni-chat/commit/f0400472ee0de0c3839ece7ff520d4cd2ffd211b) · [Sandbox Pool `de35c39`](https://github.com/Bobcat/sandbox-pool/commit/de35c394ac79736ac820f739ffcc1a90b1d31721) |
| 2b. Final tool outcomes and timings | 4,135 (+38) | 2,719 (+11) | 1,801 (0) | 8,655 (+49) | OmniChat [reviewed `c29f47a`](https://github.com/Bobcat/omni-chat/commit/c29f47a55ad6a3f8e9a1ee479d1763205bbcff39) and [voice fix `3f9367c`](https://github.com/Bobcat/omni-chat/commit/3f9367ce5688fcba323a8dc06454dfaccbc7667b) · [Sandbox Pool `de35c39`](https://github.com/Bobcat/sandbox-pool/commit/de35c394ac79736ac820f739ffcc1a90b1d31721) |
| 3. Serialize and test `chat.json` | 4,165 (+30) | 2,719 (0) | 1,801 (0) | 8,685 (+30) | [OmniChat `8d245fb`](https://github.com/Bobcat/omni-chat/commit/8d245fb8aeef0ed8c74a6978b9a3a4c4912d4f17) · [Sandbox Pool `de35c39`](https://github.com/Bobcat/sandbox-pool/commit/de35c394ac79736ac820f739ffcc1a90b1d31721) |
| 4. Read-only sandbox mount | 4,209 (+44) | 2,719 (0) | 1,821 (+20) | 8,749 (+64) | OmniChat [reviewed `ea58f93`](https://github.com/Bobcat/omni-chat/commit/ea58f9313c3801cf323876f30d52de9e2f088d4b) and [memory fix `55cdfba`](https://github.com/Bobcat/omni-chat/commit/55cdfba2c9b43d4f87010ed977f95a2ef5ff5944) · [Sandbox Pool `2173c83`](https://github.com/Bobcat/sandbox-pool/commit/2173c83d0d5da1aed7da7239b88d6abbebe9e67a) |

Phase 2b added 28 lines before review. The output-limit notice and
consistent results after stopping a spoken reply added another 21.

Phase 4 added 64 lines, including five for releasing snapshots after a
failed call. Across all phases, production code grew by 465 lines against
an estimate of 335 to 630.
