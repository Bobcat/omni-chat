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

In this example the context mode is None. The record still contains
the Python program from round 1, its result and the answer from round 2.

```json
{
  "turns": [
    {
      "model": "muse-glimmer-1.5-30b-nvfp4-vllm-serve",
      "mode": "none",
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
          "reasoning": {"original_bytes": 11, "head": "Use Python.", "tail": ""},
          "tools": [
            {"call_id": "c1", "outcome": "succeeded", "files": "unchanged"}
          ]
        },
        {"number": 2, "status": "completed", "assistant_message": 3}
      ],
      "reasoning_truncated": false
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `model`, `mode`, `thinking` | Model and context mode at the start of the turn, plus the thinking setting when known. |
| `status`, `error_code` | Turn outcome and, on failure, a safe code such as `context_limit_exceeded`. |
| `messages` | Messages in LLM Pool's `POST /v1/responses` format. Keep arguments and results as strings, including any shortening applied by the tool. |
| `rounds` | One entry per model call, numbered from 1. `assistant_message` is a zero-based index into `messages`. Omit the index if the round produced no message. |
| `rounds[].tools` | Call IDs, outcomes, result truncation, file changes and any visible activity such as search terms and numbered sources. |
| `rounds[].reasoning` | The retained reasoning for this round, with its original byte count. |
| `reasoning_truncated` | True if the retention limit removed reasoning anywhere in this turn. |

Record timing and token counts per round when available. LLM Pool
translates messages for each provider.

Preserve call order even when tools finish out of order. Match results
and outcomes by call ID within the turn. Keep a requested but unfinished
call visible without inventing a result. A failed round can contain
reasoning even when it produced no assistant message.

Include failed and interrupted turns. Exclude guest credentials,
database and request IDs, system instructions, clock and upload notices,
raw provider errors, developer traces and file contents stored outside
the conversation. Tool results and messages can themselves quote files.

### Model context

`tool_history_mode` controls what OmniChat sends automatically from
earlier turns. It defaults to **None**. The mode never changes the
stored record or limits what a tool can read from `/chat.json`.

At the start of a turn, select the model and mode. Build the eligible
history once. Text and voice use the same rules, including after a
restart or a switch between local and remote models.

| Mode | Assistant text from earlier turns | Tool calls and results sent automatically |
| --- | --- | --- |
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
notice stable. Recompute the tools and instructions as budgets expire.
Carry the reasoning required by the target model within the active loop.
Never inject stored reasoning from earlier turns into the message list.

The controller builds requests directly from the in-memory records.
It never uses the sandbox copy to reconstruct history. The
[pool client](../app/upstreams/llm/client.py) handles ordered system
messages and per-request settings.

#### Example after compaction

Suppose a future compaction feature summarizes turns 1–40 for the
model. Turn 51 starts in None.

| Turns | Model request | `chat.json` |
| --- | --- | --- |
| 1–40 | Summary | All 40 original turns |
| 41–50 | Eligible questions and visible answers | All 10 original turns, including tools and recorded reasoning |
| 51 | Current question and full working context | Current question and completed rounds at the snapshot boundary |

Compaction summaries never enter `chat.json`. The original turns
survive any number of compactions.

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
calls per turn at 4 KiB of code, 16 KiB of stdout and 4 KiB of stderr
each could add about 1.83 GiB. Both figures exclude search results,
JSON escaping and database overhead.

### Completing, stopping and failing

| Status | Chat and `chat.json` | Automatic history for the next turn |
| --- | --- | --- |
| `completed` | Keep the answer and activity | Apply the selected mode |
| `interrupted` | Keep the retained work and mark it stopped | Apply the mode and append the interruption marker |
| `failed` | Keep the question, available partial work and safe error code | Omit the entire turn, including the question |

A failed tool can lead to a completed turn if the model recovers.
A timeout, rejected call or context overflow that ends the turn is a
failure. Explain that future requests will omit the failed turn from
automatic history. With the sandbox experiment enabled, tools can
still read it.

Replay only calls with matching outcomes and results. In Full and
Placeholder, join adjacent assistant text within a turn wherever no
replayable tool pair separates the rounds. Mark unfinished calls in
activity. A stop before any visible answer or tool outcome leaves no turn.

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
| Still running | Wait for that attempt. |
| Confirmed unstarted | Restore the draft only once a late POST with that ID cannot start. |
| Stopped before any text or outcome | Restore the draft once the attempt ends. Warn if files may have changed. |
| Ended without saving the turn | Report the unsaved reply and known or possible file changes, including on reconnect. |
| Unknown ID after restart or other uncertainty | Show “Unconfirmed”. Never resend automatically or assume no file changed. |

When restoring a draft, keep its uploaded filenames. Retry with a new
request ID and reuse those uploads. A failed turn contributes no question
to automatic history. An interrupted turn remains in history even if the
user repeats the question. Never deduplicate by text.

A full disk, expired session or crash can prevent recording the failure
itself. Never turn a failed save into a confirmed empty stop. Published
files survive a stopped or failed reply. A late save cannot revive a
deleted chat.

### Read-only /chat.json in the sandbox

**Experiment.** Test whether models discover and use the file without
advice. One server setting, `sandbox_chat_json`, enables it for authorized
Python and Bash calls. Default it to `false` in `config/settings.json`.
Use `config/local.json` for a local override. With the experiment off,
omit the file and its instructions. Keep the same tools either way.

When enabled, give every call the complete recorded chat, even in None.
Include failed turns, original tool results and retained reasoning.
The question and completed rounds of the active turn appear in one
final entry with `status` set to `in_progress`. Take the snapshot just
before the model round that requests the tools. The first snapshot of
the turn ends with the user's question.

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
A read-only file /chat.json contains the full recorded conversation
in chronological order, including the current user message and
completed rounds of the current turn.

The file preserves the original conversation without compaction.
It may contain tool calls, tool results and reasoning that are
absent from your current context.
```

Keep the schema, examples and suggestions for use out of the prompt
and tool descriptions. Compare the same tasks with the setting on and
off. Record success, output tokens, tool calls and elapsed time.

#### Transfer and isolation

Use the same JSON writer as for a complete chat. Check the encoded
size before advertising the file. Create it only for an authorized
call. Keep `/chat.json` separate from `/input/chat.json`, `/output/`,
download routes and permanent storage. Mount it read-only for the
lifetime of the call. Discard it with the sandbox.

The [64 MiB allowance](persistent-chat-filesystem.md#storage-and-transfer-limits)
for input and output can already be full. Budget separate transfer and
staging space for the JSON. Recheck ownership under the chat lock.
Declare presence and byte length at admission. Send bytes only after
the authenticated pool confirms admission and volatile storage.
Reject a protocol mismatch. If the file exceeds its limit, omit the
entire file and replace the availability text with a short size notice.
Never trim the JSON or evict user files to make it fit.

### Retention and access

Apply the [guest expiry and deletion rules](persistent-chat-filesystem.md#retention-and-privacy)
to complete turns and attempts. Changing the context mode leaves them
intact. Delete them with the chat.

Return the same turn ID in the live outcome and on reload. Ordinary
chat and recovery responses carry visible text, status, safe errors,
file notices and visible tool activity. Keep source numbers unique
across a chat, including saved failures. Only the current turn's sources
can label its citations. Keep stored programs, raw results and reasoning
out of these responses.

**Sandbox access.** In every mode, an enabled tool can read earlier
programs, results, reasoning and failed turns. A model can return
excerpts through a tool or copy the file to `/output/`. Disabling the
experiment stops future mounts. It leaves copies in chat files intact.

**Remote models.** On the direct local listener, identify the remote
model and disclose its effective access before its first text or voice
request, including after restore or a switch. The provider receives
conversation text and the active loop. Placeholder and Full can also
send earlier programs automatically. Full sends their results.
When the experiment is enabled, explain that a remote model can request
earlier content through tools even in None. Public and temporary chats
use local models only.

**Public storage.** File quotas do not bound SQLite. Before deploying
with public access enabled, confirm the guest budget for complete turns
and request IDs across saved chats. The proposed starting point is
64 MiB per public guest. Include failed turns, reasoning, tool data and
metadata. Allow for SQLite overhead separately. Update **Privacy & data**
and its notice version to reflect the configured budget, retention and
tool access. Show limits only where they apply.

**Temporary Chat.** Keep the guest and tab-key checks. Keep session
data off disk and clear it when the session ends. Count messages,
arguments, results, activity and metadata once against the 4 MiB
conversation budget. Charge streamed reasoning once even when retention
keeps less. Count completion-only reasoning once. If a result or the
terminal record cannot fit, report an unsaved limit error. Keep any
published files and their status. Never save a partial turn.

### Separate projects

- **Chat export** will deliver `chat.json` to the owner.
- **Turn inspector** will request one turn on demand. Check ownership,
  prevent caching and render content as inert text. Use the same JSON
  object as `turns[i]`, without transferring the rest of the chat.
- **Context mode selector** will let the user choose the mode for the
  next turn.
- **Compaction** will manage how much earlier history fits in a model
  request.

These projects have their own design and review. None is required to
run the sandbox experiment.

## Implementation phases

### 1. Store ordered turns and build model context

Implement the schema and `ChatTurn` for saved and temporary chats.
Store tool arguments and results in every mode from the first write.
Build text and voice requests from the same ordered messages. Include
turn status, recovery, file notices and the privacy changes.

Provision the empty database and matching empty chat file tree once
during deployment, with OmniChat stopped. Keep that operation outside
application startup.

Test all modes, None → Full → None, restart and model switches. Check
mixed batches, unfinished calls, failed tools followed by success,
timeouts before text, early Stop, playback cleanup and failed saves.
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

### 3. Serialize chat.json

Write one turn or the whole chat from the same records. Compare a
single turn with its element in the complete JSON after reload and
in Temporary Chat. Check all statuses, source numbers, truncation,
missing measurements and call IDs. Verify that changing the context
mode leaves prior JSON records unchanged. Check that internal fields
never appear. This phase needs no browser endpoint.

### 4. Run the sandbox experiment

Add the switch, prompt and read-only mount for both tools. Agree the
separate byte limit and staging budget with Sandbox Pool before
implementation. Verify prompt and file presence together. Compare bytes
inside both sandboxes across rounds, parallel calls and chat modes.
In None, verify that a tool can read a previous result that the model
request omitted.

Test disabled access, a full user filesystem, an oversized chat,
a write attempt, an upload named `chat.json`, two guests with identical
filenames, expiry, cancellation and a protocol mismatch. Check
disclosure before remote use and compare tasks with the experiment off.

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
| 3. Serialize `chat.json` | +10 to +30 | 0 | 0 | +10 to +30 |
| 4. Sandbox experiment | +45 to +85 | 0 to +10 | +30 to +60 | +75 to +155 |
| **All phases** | **+290 to +455** | **+40 to +85** | **+30 to +60** | **+360 to +600** |

Recovery, voice and file notices account for much of phase 1. Phase 2
adds bounded reasoning and round metadata. Phase 3 assumes the stored
turn already has the right shape. Phase 4 reuses the authenticated socket
and existing sandbox lifecycle.

### Measured totals

After approval, record each total with its actual change in parentheses.
Link the last reviewed code commit for both repositories, even when
Sandbox Pool is unchanged. Keep the baseline fixed. Note unrelated
changes separately so they do not count against a phase's estimate.

| Phase | Backend LOC | Frontend LOC | Sandbox LOC | Total LOC | Commit hashes |
| --- | ---: | ---: | ---: | ---: | --- |
| 0. Baseline | 3,824 | 2,659 | 1,801 | 8,284 | [OmniChat `99e1b1f`](https://github.com/Bobcat/omni-chat/commit/99e1b1ff0ea5a3c3fe1d86cebd9f18ae5ae12eaa) · [Sandbox Pool `de35c39`](https://github.com/Bobcat/sandbox-pool/commit/de35c394ac79736ac820f739ffcc1a90b1d31721) |
| 1. Ordered turns and model context | | | | | |
| 2. Complete tool and reasoning records | | | | | |
| 3. Serialize `chat.json` | | | | | |
| 4. Sandbox experiment | | | | | |
