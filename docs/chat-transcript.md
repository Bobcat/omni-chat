# Chat transcripts, context and turn inspection

Store each turn once, in message order. Use it to
show the conversation, build the next model request and explain what
happened. The user can change how much tool history the model receives
without losing the original exchanges.

A **turn** starts with one user message. A **round** is one model call
within that turn, followed by any tools it requested. A turn can contain
several rounds. The final answer usually comes from a round without tools.

## Design

### What changes

Before Preparation, [ChatTurn](../app/conversation/model.py) stored a
single assistant string. The [controller](../app/conversation/controller.py)
used `text_length` and `separator_length` to rebuild earlier model
messages. A timeout or pool error could erase useful work on reload.

During Preparation, `tool_history_mode` still controls both what survives
in [SQLite](../app/conversation/store.py) and what goes into the next
request. Only Full saves result bodies.

| Consumer | Data it needs |
| --- | --- |
| Chat | The user's message, visible assistant text, tool activity, sources and final status |
| Model | Eligible earlier turns in the selected mode and the full active loop |
| Inspector | The recorded rounds, including failures and bounded reasoning |
| Sandbox | A read-only `transcript.json` generated from the permitted history |

The [Freehand paper, Appendix B](https://arxiv.org/html/2612.02442v1)
describes an editable file that can replace the next model input.
OmniChat builds requests from memory. It never reads the sandbox copy
back. The model cannot rewrite its history through a file.

### One record per turn

Use the `Message` shape accepted by LLM Pool's `POST /v1/responses`.
OmniChat already speaks this format. LLM Pool handles provider-specific
translation. Keep the HTTP boundary.

Here is a saved text turn with one tool call and a final answer. The
example omits storage IDs, browser activity and inspector details.

```json
{
  "model": "muse-glimmer-1.5-30b-nvfp4-vllm-serve",
  "status": "completed",
  "messages": [
    {"role": "user", "content": "Calculate 100 times 10 with Python."},
    {
      "role": "assistant",
      "content": "I'll calculate it.",
      "tool_calls": [{
        "id": "c1",
        "type": "function",
        "function": {"name": "run_python", "arguments": "{\"code\":\"print(100 * 10)\"}"}
      }]
    },
    {"role": "tool", "tool_call_id": "c1", "content": "{\"stdout\": \"1000\\n\"}"},
    {"role": "assistant", "content": "The result is 1,000."}
  ]
}
```

Keep the user message once and each assistant message in its original
round. Store call arguments and result text as sent, including any
truncation the tool applied. Keep the original call order even when tools
finish out of order. Link each new outcome to its call ID and round.
Keep it even if the body is omitted. Store a `tool` message only for a
retained body. Generate placeholders at request time. A call without
an outcome did not finish. An outcome without a body means that the
result was not kept.

Keep turn and request IDs, model, mode, status, safe error code and
round information outside the messages. Return the turn ID with the
saved outcome so the live reply and reopened chat open the same record.
Record which round produced each assistant message and tool event.
A round that failed before producing a message can still have a number,
status and reasoning. Keep source numbers unique across the chat,
including those in saved failures. Only the current turn's sources
can label its citations.

Join text rounds with the existing paragraph breaks for the chat,
Minimal and None. Remove the split lengths and answer slicing from the
normal read and write paths. Keep cumulative requests out of storage.

When audio playback is active, only the playback finalizer saves the
turn. On completion, stop or model failure, keep the words acknowledged
as played in each round and the results of tools that already ran.
Ignore late playback events. Use the visible text when speech synthesis
falls back to text. A complete text answer can still count as completed.

### Completing, stopping and failing

| Status | Chat and inspector | History for the next turn |
| --- | --- | --- |
| `completed` | Show the answer and activity | Apply the selected mode |
| `interrupted` | Show the retained portion and mark it stopped | Apply the mode and the existing interruption marker |
| `failed` | Show the question, available partial work and a safe error | Omit the entire turn, including the question |

Replace the stored `interrupted` flag with this status. A failed tool can
lead to a completed turn if the model recovers. A timeout, rejected
call or context overflow that ends the turn is a failure. Record a safe
code such as `context_limit_exceeded`. Exclude raw provider error bodies
and authentication details.

On failure, tell the user “This turn will be left out of later messages.”
Keep the file publication status with each tool outcome, even in None.
Report saved file changes only when the file store confirms publication
and the output paths or contents changed. Python can save output before
failing, and quota checks can reject a successful run. When publication
is uncertain, say that files may have changed.

On interruption, replay only calls with outcomes. Follow the assistant
message with their results or placeholders in call order. Mark unfinished
calls in activity. A stop before any visible answer or outcome leaves no
turn.

### Recovery and retries

Reject invalid or unauthorized requests before creating a turn. For
browser sends, identify the attempt by chat and request ID. Check
ownership and claim the ID before tools can run. Reject a duplicate of
an active or recorded attempt. Save the terminal outcome once, while
the chat still exists and the caller owns it.

Recovery can overtake a POST waiting for model validation. Resolve the
original ID before offering a retry. Return an explicit recovery state.
An empty list of turns cannot establish what ran. Keep the claim in
SQLite for a regular chat and in session memory for Temporary Chat.
Reserve space for the terminal state when claiming the ID. At startup,
after taking the database lock, mark unfinished claims from the previous
process as “Unconfirmed”.

| Recovery state | Browser behavior |
| --- | --- |
| Saved outcome | Show that turn once, including any failure. |
| Still running | Wait for that attempt. |
| Confirmed unstarted | Restore the draft only if a late POST with that ID cannot start. |
| Stopped before any text or outcome | Restore the draft once the attempt has ended. Warn if files may have changed. |
| Ended without saving the turn | Report the unsaved reply and any known or possible file changes, including on reconnect. |
| Unknown ID after restart or other uncertain outcome | Show “Unconfirmed”. Never resend automatically or assume no file changed. |

A retry gets a new ID. Only the retry contributes a question after a
**failed** or confirmed unstarted attempt. An interrupted turn stays
in history even if the user asks the same question again. Never deduplicate
by text.

A full disk, expired session or crash can prevent recording the failure
itself. Report an unsaved outcome when possible. Never revive a deleted
chat. Published files survive a stopped or failed turn.

### Building a request

Use one path for the first model call and every continuation. At the start
of a turn, select its mode and model. Build the earlier history once from
the eligible turns. Add the current clock, any upload notice and the new
question. Append each new assistant message and its matching results to
that working list. Keep the clock and upload notice stable for this loop.

| Earlier turns | Assistant text | Tool calls and results |
| --- | --- | --- |
| Full | Keep round boundaries | Original calls, arguments and matching result bodies |
| Placeholder | Keep round boundaries | Original calls and arguments, with each result replaced by its status under the same ID |
| Minimal | Prefix the visible answer with the ordered tool outcomes | No structured calls or results |
| None | Visible answer only | No calls, results or tool summary |

In the example above, Minimal starts with `[Tools used: run_python (succeeded)]`.
Keep repeated calls. A turn without tools needs no prefix. These are the
[four existing modes](archive/model-context-and-tools.md#the-same-turn-in-four-modes).

**The active loop always runs in Full.** Keep the reasoning required by
the target model inside that loop. Earlier turns never contribute reasoning,
old clocks, upload notices, browser events or diagnostics from the inspector.
The [pool client](../app/upstreams/llm/client.py) still handles ordered
system messages and per-request settings. Recompute the available tools
and instructions when tool budgets expire. A stored turn ending in an
assistant message is only part of a request. The next request ends with
the new user message or the current tool results.

From phase 1, new turns recorded in None can later supply Full. Switching
back removes the structured tool history from subsequent requests.
Visible answers and files may already quote results. The same rules
apply after reopening the chat or switching models.

### Earlier records and Preparation

Convert existing rows once, in a transaction. Preserve IDs, dependent
rows, file links and composite foreign keys. A table drop can cascade
into older attachment tables. Test the upgrade and rollback with the
[legacy database fixture](../tests/test_conversations.py). Stop OmniChat
before taking a private database backup. Convert and verify offline so
startup cleanup cannot delete files during the upgrade. On failure,
restore and verify the backup. Remove it before starting OmniChat.

For an existing database, stop OmniChat and run the following command
from the updated checkout as the service user. Pass the actual database
path used by the service (`OMNICHAT_CHAT_DB` if set).

```sh
.venv/bin/python -m app.conversation.upgrade /path/to/chats.sqlite3
```

The [converter](../app/conversation/upgrade.py) takes the service lock,
creates a private `.before-transcript` backup beside the database and
checks integrity and foreign keys. It removes the backup after a verified
conversion or restore. If the command fails, keep OmniChat stopped and
check the error before retrying. Preserve any remaining backup until the
database has been verified. Start the updated service only after success.
A new database needs no conversion.

- With `tool_rounds`, split at the recorded lengths and associate outcomes
  with calls in order. Only conversion uses the old split lengths.
- Without them, keep one assistant message and the ordered outcomes.
  Leave unknown round numbers and call IDs unset.
- Map the old interruption flag to interrupted or completed. Leave the
  historical mode unknown when it was never recorded.

Apply the same rules to old rows and turns saved during Preparation,
including after restart and in the sandbox view.

| Available data | What can be replayed |
| --- | --- |
| Visible text without recoverable boundaries | Keep it together. Minimal can still use recorded outcomes. |
| Call and confirmed outcome, result body deliberately omitted | Use a status placeholder even in Full. |
| Complete call and result | Apply the selected mode. |
| Unfinished call | Keep activity for inspection. Omit the unmatched call from replay. |

In Full and Placeholder, join adjacent assistant text **within a turn**
wherever no replayable pair separates the rounds. Use the usual paragraph
break and append any interruption marker to the trailing text. Keep the
recorded rounds for inspection. Apply this rule to the sandbox view too.

For example, a Preparation turn in None can retain “Checking.” and
“Done.” in two rounds with no saved calls. Full then sends a single
assistant message, `Checking.\n\nDone.`. Never infer missing data from
UI activity. Label missing detail as unavailable.

### Reasoning for the inspector

Keep up to **64 KiB of UTF-8 reasoning text per user turn** across all
rounds, including the final round. The limit applies only to the copy for
later inspection. It has no effect on live display, generation limits or
the reasoning carried to the next round. The model receives no limit
notice. Start retention when the inspector ships. Load saved reasoning
only for the inspector. Keep it out of the replayable message list.

Use streamed reasoning, including a partial stream on failure. If no
fragments arrived, use completion text from the reasoning field when
available, even for an answer without calls. Count only one copy. Leave
the continuation's original model input intact.

- Through 65,536 bytes, keep the whole text, even when a character
  crosses the midpoint.
- Above the limit, keep the first 32 KiB and last 32 KiB across the turn.
  Move cut points inward to complete UTF-8 characters. Bound the retained
  copy while streaming, including when a turn fails.
- Keep the original byte count and the retained portions per round.
  Set `reasoning_truncated` on the turn if any bytes were omitted.
  Show the gap where it occurred, even if it spans entire rounds.
  Generate the omission notice in the inspector.

For rounds of 10, 20, 30, 20 and 10 KiB of ASCII text, the inspector
keeps 10, 20, 4, 20 and 10 KiB. Round three shows its first and last
2 KiB with a 26 KiB gap.

In 126 single-turn trials with thinking enabled, the median was 1,203
characters and the maximum was 11,875. All fit even at four bytes per
character. Longer PDF trials recorded only tokens and are excluded.
For 10,000 turns the reasoning cap alone allows 625 MiB. Eight code
calls per turn at the current limits (4 KiB of code, 16 KiB of stdout
and 4 KiB of stderr each) could add about 1.83 GiB. Both figures
exclude search results, JSON escaping and database overhead.

### What the user can inspect

Open the inspector from one reply, including a failed reply with no
answer text. Start with the model, mode, outcome and ordered rounds.
Show which tools ran, how they ended and any missing information.
Expand a round to see its assistant text, tool arguments, results and
available reasoning. Label a shortened tool result separately from
shortened reasoning. Make long text readable and copyable on a phone.

Keep the same turn ID after reload. In ordinary history and recovery,
allow only the existing visible activity fields, including search terms,
source titles and links, tool names, status, truncation and safe errors.
Include the file publication status so a notice survives reload.
Fetch stored programs, result bodies and reasoning on demand through
an owner-checked, non-cacheable detail request. Render them as inert
text. Leave exact request inspection to the separate local developer trace.

### A read-only file for Python and Bash

**Proposal for review.** Generate `/transcript.json` for each authorized
sandbox call from the same in-memory history used for that model round.
Use a dedicated read-only path so an upload named `transcript.json`
remains an ordinary file under `/input/`. Document the path in the
file instructions. Python can, for example, count repeated identifiers
in earlier answers without the model copying the text into its program.

The JSON object contains a `turns` array in conversation order. Each entry
holds `model` and `messages`. Use the same message format as the saved turn.
Include the current question and earlier complete rounds of the active
turn. Take the snapshot before the current batch of calls. All calls in
that batch see the same transcript. Keep file snapshots per call under
the chat lock. Bash may already see a file that Python published earlier
in the same batch.

Use the selected mode for earlier turns. Exclude failed turns, reasoning,
system instructions, clock and upload notes, trace data and internal IDs.
Keep the call IDs needed to match results. Apply the same exclusions to
summaries. A model can copy the file to `/output/`, even during the
active loop in None. The mode controls the next generated snapshot.
Any files the tool saved remain readable.

Generate the file only for a call. Keep it outside the upload and output
trees, download routes and durable storage. Preserve ownership checks
and the [chat file lock](persistent-chat-filesystem.md#concurrent-tool-calls).
The [64 MiB allowance](persistent-chat-filesystem.md#storage-and-transfer-limits)
can already be full. Budget separate transfer and staging space. Declare
presence and bounded length at admission. Send bytes only after the
authenticated pool confirms admission and volatile storage. If the file
exceeds the agreed budget, omit it entirely and tell the model. Reject
a protocol mismatch. Never cut the JSON or evict user files.

### Compaction

**Proposal for review.** First try explicit compaction of an older prefix
of complete turns. Keep the recent turns and all current tool pairs intact.
Use only history allowed by the selected mode. A summary replaces that
prefix in later requests and the corresponding sandbox view. The original
turns remain available in chat and in the inspector.

Record the summarizing model for inspection. Reuse a summary across
models only if the covered turns, mode and permitted content still match.
Check that the request fits the target model. A switch from Full to None
must never carry a summary of Full tool output into None. Discard a
failed, stale or larger summary and keep the prior usable history.
Decide the trigger, verbatim content and measure of savings before
building it. Automatic thresholds and model edits to `transcript.json`
are outside this first version.

### Retention and access

Delete details and summaries with the chat. Keep the existing ownership
checks and [guest expiry rules](persistent-chat-filesystem.md#retention-and-privacy).
A switch to None does not erase stored data.

**Public profile.** File quotas do not bound SQLite. The same process
serves both listeners. Before deploying Preparation on a server with
public access enabled, agree a per-guest storage limit and update
**Privacy & data** and its notice version. Include repeated failures
that save a question without an answer. Defer that deployment until
the limit and notice are in place. The proposed `public_guest_turn_bytes`
setting is 64 MiB per guest across saved chats. Count the UTF-8 bytes
of the stored messages, activity, outcomes, rounds and model plus 128
bytes per turn or outstanding request ID. This is a content budget.
SQLite indexes and other database overhead take additional disk space.
Privacy notice version 4 shows the configured limit and explains what
happens to failed turns. Revisit both before storing programs
and results in every mode and again before retaining reasoning. All
three can contain personal data and excerpts of files.

**Local listener.** The public notice does not open here. Before a
remote model's first text or voice request, show the model and effective
history scope, including on restore and after a change. In every mode
the provider receives conversation text and the active tool loop.
Tools can read existing chat files. Placeholder and Full can send prior
programs. Full also sends their results. Public and temporary chats
remain limited to local models.

[Temporary Chat](../app/conversation/temporary.py) uses the same turn
semantics in session memory only. Keep the guest and tab-key checks.
Count arguments, results and metadata once against the existing 4 MiB
conversation budget. Charge streamed reasoning once even when
the inspector retains less. Include completion-only reasoning once.
If the terminal record cannot fit, return an unsaved limit error. Never
publish a partial turn or imply that earlier file writes were undone.
Keep temporary data off disk and clear it when the session ends.

### Decisions to make before each change

| Before | Decision |
| --- | --- |
| Deploying Preparation with public access enabled | Confirm the storage budget and notice for saved failures. |
| Phase 1 | Agree the storage budget for full tool data in every mode before public use. |
| Inspector | Confirm access by profile and reassess the budget for saved reasoning. |
| Sandbox file | Confirm path, scope and size policy. Decide whether the model should ever have broader read access than the selected mode allows. |
| Mode selector | Decide whether the choice belongs to the chat or the user, and what a new chat inherits. |
| Compaction | Agree the trigger, recent history to keep and how users can inspect or remove a summary. |

## Implementation phases

Review this design before starting Preparation. The order after
Preparation is a proposal. Each phase must work on its own.

**Preparation. Store ordered messages and turn status.** Replace the
combined assistant string and split lengths. Keep the existing mode-based
retention of tool data for this phase. Record failed turns and update the
browser, recovery responses and privacy notice together. Use a single
history builder for text and voice. Compare all four modes before and
after a restart. Test a mixed batch, a tool failure followed by success,
a timeout before any text, a late POST racing recovery, a duplicate ID,
stopped voice and a model error followed by playback cleanup. Test the
upgrade and rollback, failure to save and a temporary session that fills
during finalization. Reopen None in Full and stop a turn with one
pending call. Check for adjacent assistant messages in each case.
Compare live and restored turn IDs. Test an early Stop, a restart during
a tool call and a disconnect after an unsaved reply. Check the file
notice after a Python error with saved output, an unchanged output tree
and a quota rejection.

1. **Separate retention from context.** Keep calls and results in every
   mode. Test None → Full → None, old rows with missing data, expiry,
   deletion, Temporary Chat limits and a switch to a remote model on
   the local listener. Check disclosure before sending.
2. **Read-only transcript.** Add the agreed sandbox transfer and mount
   for both tools. Test consecutive batches, parallel calls, a full user
   filesystem, an oversized transcript, two guests with identical filenames,
   session expiry and a write attempt. Inspect the bytes from inside each
   sandbox. Verify that None cannot recover old tool results from this file.
3. **Turn inspector.** Add bounded reasoning retention and a round
   timeline together. Check completion-only reasoning, exact limits,
   split UTF-8, gaps across rounds and a failed final stream. Verify
   that trimming leaves live requests intact. Compare restored and
   temporary turns on desktop and mobile. Test inert tool output,
   deletion and access by another guest.
4. **User-selectable mode.** Keep None as the initial default. Apply a
   change on the next user message. Verify the same behavior in voice,
   after restore, across model switches and in the sandbox view. Check
   that the selector explains the difference between sending and saving.
   Test Full and Placeholder with earlier calls and thinking enabled,
   including DeepSeek, before offering those combinations. Never fill
   provider requirements with stored inspector reasoning.
5. **Compaction.** Compare an original and compacted request. Test the
   summary boundary, tool pairs, a concurrent new turn, an interrupted
   summary, mode and model changes, an oversized current turn and undo.
   Confirm that the chat and inspector still show the original exchanges.

### Pull requests and reviews

Start each phase on a dedicated branch from `main`. Open a PR and
request review before merging. For a Sandbox Pool change, link the two
PRs and review the client and service together. Include the deployment
order and a check for version mismatch.

Use [the review workflow](../AGENTS.md#review-files). Pin the base,
target commit and PR link. Ask for concrete findings by severity and
architecture suggestions separately. Resolve blockers and review the
updated commits. After approval, record the code totals and hashes below
before merging. Verify the merged totals before starting the next phase.

## Lines of code by phase

Use the [filesystem project's counting rules](persistent-chat-filesystem.md#lines-of-code-by-phase).
Count tracked Python under `app/` and `sandbox_pool/` and JavaScript under
`static/src/` at the named commits. Exclude tests, generated code including
`tts_pb2.py`, `static/src/vendor/`, blank lines and comment-only lines.
Record the last reviewed code commit for each repository, even when
Sandbox Pool is unchanged. Keep the baseline fixed and note unrelated
changes between phases.

| Phase | Backend LOC | Frontend LOC | Sandbox LOC | Commit hashes |
| --- | ---: | ---: | ---: | --- |
| 0. Baseline | 3,824 | 2,659 | 1,801 | [OmniChat `99e1b1f`](https://github.com/Bobcat/omni-chat/commit/99e1b1ff0ea5a3c3fe1d86cebd9f18ae5ae12eaa) · [Sandbox Pool `de35c39`](https://github.com/Bobcat/sandbox-pool/commit/de35c394ac79736ac820f739ffcc1a90b1d31721) |
| Preparation. Ordered messages and turn status | | | | |
| 1. Separate retention from context | | | | |
| 2. Read-only transcript | | | | |
| 3. Turn inspector | | | | |
| 4. User-selectable mode | | | | |
| 5. Compaction | | | | |
