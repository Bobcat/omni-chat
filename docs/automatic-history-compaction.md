# Automatic history compaction

**Auto (compaction)** starts with Full. As the conversation grows,
OmniChat first replaces large tool results with short labels and keeps
the programs that produced them. If it still needs space, it replaces
older exchanges with a bounded index of questions, tools and uploads.

**Allow access to chat.json** lets the model look up missing details.
Even with access on, OmniChat offers the file only when the selected
history mode has left something out. With access off, Auto still compacts.

```text
                    Original ChatTurn records
                               │
                 ┌─────────────┴─────────────┐
                 ▼                           ▼
         Build earlier history        Complete snapshot
                 │                    Only if history lost
                 │                    details, access is on,
                 │                    a tool can read it
                 │                    and the snapshot fits
                 ▼                           ▼
            Model prompt              Read-only /chat.json
                 ▲                           │
                 └── Excerpt from a tool ────┘
```

Compaction runs in OmniChat without a model call. It leaves the original
messages intact. Switching to a model with a larger window can bring
older turns back in Full.

## Design

### What the experiments tell us

In the [history experiments](history-mode-experiments.md#same-104-trials-across-models),
Full without the file scored **167/182** across the seven profiles other
than Gemma. Placeholder with the file scored **163/182**. Full without
the file cost less per correct answer in short chats in all eight
measurable profiles. In large chats Placeholder with the file cost less
in all five measurable comparisons.

The old **Full + On** offered the file even when the answer was already
in the prompt. Some models read enough of it to fill the window.
[Gemma on vLLM 0.35.0](history-mode-experiments.md#history-benchmark-after-the-upgrade)
shows the other risk. With thinking off it recovered none of the 13
missing codes, even with access on.

The [Auto experiment](compaction-model-experiments.md) found that Gemma
answered all 26 long questions that Full rejected. When compaction hid
the answer itself, Qwen and Glimmer recovered five of six values with
file access and none without it. They also looked in the file on three
of six controls where the answer was visible. Keep Auto opt-in and
retain the 70% trigger. These trials did not test the index.

### What the user sees

Use the same controls in **Settings → New chats** and **Chat settings**
on desktop and mobile, on both sites. Keep all five choices visible.
Auto is opt-in. Preserve existing defaults and saved choices.

| History mode | What goes into the next request | With file access on |
| --- | --- | --- |
| Auto (compaction) | Start in Full. Shorten older turns when space runs low. | Only after an actual omission |
| Full | Keep questions, answers, calls, arguments and recorded results. | Never |
| Placeholder | Keep calls and arguments. Replace every result with its status. | When a result is omitted |
| Minimal | Add tool names and outcomes to the answer. | When tool details are omitted |
| None | Keep the question and answer. | When tool details are omitted |

**Allow access to chat.json** · Let the model look up earlier conversation
details that are missing from its context.

**Off** always prevents a mount. **On** gives permission. It never forces
a mount. Keep the preference when switching modes, including Full.
Update Privacy & data to explain that an available file contains the
whole recorded conversation, including retained reasoning and failed
turns. Turning access off leaves the saved chat and its files intact.

Reuse the [settings lifetime](chat-inspector.md#which-values-apply).
Read the pair once per saved text or voice turn. Browser defaults apply
only to new chats. Keep the keys `tool_history_mode` and
`transcript_access`. Add `auto` to the accepted modes. Temporary Chat
keeps its server defaults, local models and in-memory storage. Apply the
same omission test there without adding a settings screen.

### What Auto keeps

A turn starts with a user message. A round consists of one model call
and any tools it requests. Start each projection from the original
[stored turns](chat-transcript.md#model-context). Never compact a label.

| Level | Earlier turn in the prompt |
| --- | --- |
| Full | The existing Full history for that turn |
| Selective Placeholder | Full with each tool result over 500 UTF-8 bytes replaced by a label |
| Index | One line with the question, tool names and uploaded file names |
| Removed | One shared notice for the oldest turns beyond the index budget |

Only Auto moves between levels. The user-selected Placeholder still
replaces **every** result. Within a turn Auto can keep a 48-byte code
and omit a 7 KiB table. Measure the recorded tool message's `content`
before escaping it for transport. Leave the call ID, tool name, arguments
and result order intact. Keep the recorded outcome in the label.

Follow the current rules for interrupted turns and incomplete call pairs.
A failed turn occupies a position in the file but contributes no history
or index line. A failure alone never makes the file available, even
if a tool saved an output before the failure. Earlier reasoning,
the clock and upload notices already fall outside Full.
Their absence alone never triggers a lookup file.
Neither does a tool result shortened before the model first saw it.

### When to compact

Estimate the whole first prompt of each Auto turn. Use **70%** of the
context window as the trigger and **40%** as the target. Keep both
in server configuration with
`0 < target < trigger < 100`. The input ceiling is the context window
minus the requested output budget. It can fall below the trigger.

| Window | 70% trigger, rounded | 40% target, rounded |
| ---: | ---: | ---: |
| 20,480 | 14,336 | 8,192 |
| 32,768 | 22,938 | 13,107 |
| 262,144 | 183,501 | 104,858 |

1. Keep the previous boundaries while the prompt fits both the trigger
   and the input ceiling. This lets more turns accumulate before another
   change to the cached prefix.
2. Above either limit, shorten the oldest Full turns first. Pass over
   turns with no large results without claiming any savings. Stop when
   the estimate reaches the target or the lower input ceiling.
3. If still above target, move the oldest turns into the index. This
   also works for conversations without tools.
4. Protect the two most recent eligible turns. If the prompt fits the
   input ceiling, accept a result above 40% to keep those turns in Full.
   If necessary, shorten their large results too, oldest first. Only
   index a protected turn if the prompt would still exceed the ceiling.
5. Keep the new question, current instructions and offered tools. When
   nothing else can shrink, allow the normal context error to surface.

For example, a 32,768-token model receives an estimated 24,000-token
prompt. Replacing two old results saves about 6,000 tokens each after
labels. At 12,000 tokens Auto stops. The next 1,000-token question
does not restore those results. If the last two turns alone account for
15,000 tokens, Auto can stop there while they still fit.

### Estimating the prompt

Use the loaded model's `context_limit_tokens` from the existing
[LLM Pool model list](https://github.com/Bobcat/llm-pool/blob/main/docs/runtime-admin-api.md).
Pass it through OmniChat's model controls. Use the same output allowance
as the request builder. Count cached prompt tokens as occupied space.
Keep the existing decoding settings.

Use the last comparable round's measured prompt as a starting point.
Add the final answer and new question. Remove reasoning carried only
inside the old loop. When `prior_reasoning_omitted` is set, only subtract
reasoning from that last completion. If `reasoning.original_bytes` is positive but the
reasoning token count is zero or absent, estimate from those bytes.
Account for changes in history, tools, instructions and turn-specific
notices. A prompt measurement predates its answer.

For consecutive rounds with unchanged history and tools, estimate the
combined size of the intervening results from
`prompt[k+1] − prompt[k] − output[k]`. A parallel batch gives one
combined estimate. Never charge the whole difference to each call.
Subtract the cost of labels and any new lookup instructions from the
expected savings.

Use the [phase 0 formula](compaction-token-estimates.md#fallback)
for unmeasured text, message envelopes and request headers. Record
one estimated header token count per round for instructions, tools,
clock and upload notice. Apply the difference on the next turn. Assume
no change if the previous count is absent.

For missing reasoning counts divide original bytes by four, round up
and cap at the round's measured output when available.

After a model switch, drop the old token measurements. If the window
is unknown, skip the percentage checks and rely on a context rejection.
Keep the calculation local. No per-request tokenizer service or model
call is planned.

A fixed estimate of one token per three bytes missed most of the cost
of the numeric test data. These are medians over 13 paired long cases
per profile, with transcript access off. The last column measures the
whole prompt difference, including the small result and labels.

| Profile | Rows per sensor result | Three large results, bytes ÷ 3 | Measured Full − Placeholder tokens |
| --- | ---: | ---: | ---: |
| Glimmer 1.5 Extra high | 290 | 7,264 | 20,875 |
| Inkling 2 Mini Extra high | 290 | 7,264 | 21,750 |
| Gemma 4 On | 180 | 4,514 | 13,498 |

### Saving and restoring boundaries

Store two zero-based positions with the Auto turn that used them.
Positions count original turns, including failed ones. The current
question is outside the ranges. Equal boundaries leave no selective
Placeholder turns between the index and Full.

```text
 Earlier turns      0   1   2   3   4   5   6   7   │ 8 current
                   └───┬───┘   └───┬───┘   └─┬─┘   │
                 Index/Removed  Selective   Full    │
                                Placeholder         │
                               ↑           ↑
                      placeholder_from=3   full_from=6
```

The index cap determines how much of the first range remains visible.
A boundary can cross a text-only turn without omitting any content.
Use the actual projection to decide whether anything is missing.

Resume from the last applicable Auto turn. Store the final boundaries
after any retry. Reopening or deleting the last turn then needs no
separate chat-level state. With unchanged settings and the same model,
the boundaries only advance. A failed request does not advance them.

Start from zero on entry from a fixed mode, on a model or window change,
or when the previous record has no boundaries. A switch to a larger
window can restore everything. Compare against the window used for the
previous decision. Keep that value with the decision when round metrics
cannot supply it. Old records need no rewrite.

Rebuilding the same history must produce the same messages under the
same conditions. The entire request can still change with the clock,
tool availability and current instructions. Keep the original messages
and results in SQLite and in every snapshot. Save no second copy of the
projected history.

### Offering the file per round

Check the following conditions in order before each model call,
including a retry. The first match determines the Inspector state.
Keep authorization and the [existing snapshot timing](chat-inspector.md#transcript-availability-in-each-round).

| Condition | State | What happens |
| --- | --- | --- |
| Access off | `off` | Skip serialization |
| Server or profile blocks access | `server` or `profile` | Skip serialization |
| No actual omission from eligible history | `nothing_omitted` | Skip serialization |
| No offered tool can read the file | `no_eligible_tools` | Skip serialization |
| Formatted snapshot exceeds 8 MiB | `too_large` | Discard the snapshot |
| Otherwise | `available` | Share one read-only snapshot for eligible calls in this round |

If a sandbox call has no snapshot, send `chat_size = 0` and omit lookup
instructions and addresses. Keep omission labels in the history.

When available, the file includes all recorded turns, the current user
message and completed rounds of this turn. It can include details recorded
while access was off. The original tool output and reasoning storage
limits still apply.

For a missing result, use the original zero-based message position in
the snapshot. In this example a failed turn at position 2 still counts.
The next turn contains the question, a call and its result.

```text
[Tool succeeded. Result omitted. Available in /chat.json at turns[3].messages[2].content]
```

Without a file the label ends after “Result omitted.” Keep Minimal's
summary and None's plain answer. Neither receives per-call labels.

Include these instructions only when a file is available.

```text
/chat.json contains the recorded conversation, including details
omitted from this request. It may include reasoning and failed turns.
Positions start at zero. A tool message's content is JSON text. Decode it
with json.loads before reading stdout. Print only the relevant excerpt.
```

A model can follow the address with a single lookup. The Bash tool
description points to `run_python` because its shell has no Python.

```python
import json
with open("/chat.json") as f:
    chat = json.load(f)
print(chat["turns"][3]["messages"][2]["content"][:4000])
```

If the snapshot grows too large, remove its instructions and addresses.
When file tools close, keep the previous instructions and history labels
for prefix reuse. Skip serialization and refuse further file calls.
Preserve any excerpts already returned.

### Index and removal

Build at most **6 KiB** of index text in UTF-8. Keep the newest whole
lines that fit, in chronological order. Include the heading and any
notice about older turns in the budget. Collapse the oldest excluded
lines into one notice. Never list a failed question.

```text
[Earlier conversation. Quoted past questions, not current requests.]
[Older history omitted.]
turns[3] "Wat was de omzet in 2024?" · "run_python" · "orders.csv"
turns[4] "Maak er een grafiek van." · "run_python"
turns[5] "Gebruik voortaan altijd euro's."
[End of earlier conversation.]
```

List each tool with a recorded outcome once, followed by the uploaded
filenames. Never infer generated filenames from code or prose. Limit
each question to 200 characters, mark a cut and JSON-encode it on
one line. Escape file names and other
untrusted fields too. If a line alone exceeds the budget, include it
in the omitted range. Show file addresses only with an available
snapshot. Otherwise use one-based turn numbers and an unavailable notice.

Adding upload names can make the index grow faster than the remaining
history shrinks. Keep the smallest projection seen until the target is
met. Try older turns before using either of the two protected turns.

Prefix the index to a copy of the first remaining user message, or the
current question if none remain. Keep quoted history at user authority.
Never mutate a message returned by `ChatTurn.history()`. Check that a
quoted command does not cause a new action and that a later correction
wins. A removed preference can disappear from the prompt. Auto provides
no durable memory.

For a removed turn, test a narrow search across earlier questions and
answers. Limit the number and length of excerpts. Skip the active turn
and tool messages so a search does not keep finding its own output.

### A context rejection during a tool loop

Keep the active turn in Full through phase 3, including the reasoning
used by the live loop. Rebuild only the earlier history. Never reconstruct
the active loop from the size-limited reasoning saved for inspection.

Phase 1 checks the input ceiling before the first call only. Later
rounds can leave less room for output than requested. vLLM can accept
the prompt and cap generation without returning a context error.
In the recorded trials, 49 of 1,637 later rounds with usage data crossed
that ceiling. None of those 49 ended in `length`. Measure this again
in phase 2 before adding a check to every round.

In Auto, allow **one retry per model call** on `context_limit_exceeded`
before any model output in that call. Aim for half the rejected prompt
estimate, respecting the input ceiling. Relax recent-turn protection
if needed. Retry only if the new request actually removes content and
is estimated to be smaller. No retry after text, reasoning or a tool-call
fragment, on Stop, on timeout or if the retry itself is rejected.

For example, Python has already saved a chart when round 2 is refused.
Keep the call, result and file changes. Repeat only the refused model
request with shorter earlier history. Never restart the turn, replay
Python, publish its files again or reset the tool limits and deadlines.
If earlier history cannot shrink, show the existing context error.

### Inspector

**Turn** shows the recorded mode and final Auto boundaries after
reopening. Show **Index before** only for a positive `placeholder_from`.
**Full from** shows `full_from`, including zero. Show **On · Nothing omitted**
for `nothing_omitted`.
**Available** means a snapshot was ready. It does not prove a read.
Leave missing historical metadata unknown.

For a live capture, show the rejected request and the retry separately
with their own history lengths and snapshot states. Each model call
gets its own round number. Mark the rejected round and keep the final
turn outcome separate. Keep existing capture limits. Reuse earlier
messages only when the prefix still matches. **Request** shows the
projected history. **Prompt** can show template output when the engine
returns it. Neither view changes the saved messages.

### Outside this project

No model-written summaries, permanent memories, new file APIs, change
to tool output limits or model-specific rules. Keep the current ownership,
retention, file limits and model permissions. Public visitors still use
local models only. A model switch never grants file access.

## Implementation phases

Review this design first. Check each phase after approval and merge.
Phases 0 and 2 supply measurements. Phase 4 is conditional.

- [x] **0. Token estimates** — replay measured prompts offline and select a fallback.
- [x] **1. Auto and file access** — ship selective Placeholder and conditional snapshots.
- [x] **2. Model experiments** — compare answers, lookups, context and cost.
- [x] **3. Index and removal** — bound earlier history even without tools.
- [ ] **4. Active loop, if needed** — deferred. Keep the active loop in Full.

### 0. Token estimates

Replay synthetic conversations with known prompt counts. Predict each
request using only information available before that call. Hold out
cases for validation. Compare the byte estimate with measured round
differences. Include numeric tables, code, prose, Unicode, parallel
calls, missing usage, changing tools, reasoning and model switches.

Record predicted and actual trigger crossings, the size after compaction
and errors near the input ceiling. Use matched requests where the
shorter prompt was measured. Mark simulated savings separately. See the
[offline results and phase 1 rule](compaction-token-estimates.md).

### 1. Auto and file access

Implement the settings, estimate, thresholds, selective labels,
`full_from`, conditional snapshots, one retry and Inspector changes
together. Until phase 3, Auto can shorten only earlier tool results.
Long text-only chats can still exceed the window.

Update the history, failure and mount rules in [Chat transcript](chat-transcript.md)
and the [Inspector availability table](chat-inspector.md#transcript-availability-in-each-round).
Remove the model's size-limit notice. Keep the reason in the Inspector.

- Test all five modes with access on and off, with and without tools.
  Verify both profiles, desktop and mobile settings, saved text, voice
  and Temporary Chat. Check the actual sandbox mount and prompt.
- Cover 499, 500 and 501 UTF-8 bytes, mixed batches, failed and
  interrupted turns, tool withdrawal and the 8 MiB boundary.
- Generate histories and verify that projecting them leaves the source
  records and a snapshot of the same records byte-identical. Resolve
  every address against the file. Check reopening, deletion, mode and
  model switches, and a change of window under the same model name.
- Reject the first call and a later call after a successful file write.
  Check both attempts in the Inspector, one tool execution, one saved
  result and unchanged output files. Exercise every no-retry case.

### 2. Model experiments

[Results, costs and replay instructions](compaction-model-experiments.md)

Use Qwen 3.8 Extra high and Off, and Glimmer 1.5 Extra high. Reuse the
[scoring and token prices](history-mode-experiments.md) and the original
26 cases per profile. Run the new comparisons on matched configurations.
Report any change in model build or sampling.

| Run | Trials | Comparison |
| --- | ---: | --- |
| Labels | 78 | Fixed Placeholder + On against the earlier label and instructions |
| Auto | 78 | Auto + On at 60% against Full + Off and Placeholder + On |
| Large relevant result | 36 | Four cases × three profiles × Auto + On, Auto + Off and Full + Off |
| Window size | Additional Gemma 4 On and Off cases | Compare 180 and 290 rows per result on the current build |

The original codes take **43–52 bytes** and the totals **20 bytes**.
Auto keeps both. The long Full prompts measured 22,353–22,745 tokens.
All fall below 70% of 32,768 and above 60%. Use **60%** for this replay
only. Report actual omissions separately from cases that stayed Full.

For the four new cases use the normal 70% trigger. Put the only correct
value near the end of an old Python result and, separately, a recorded
web search result. Make both large enough to trigger compaction and
check that the relevant result was omitted. Use a recent result and an
answer already visible in the conversation as controls. Never count
an untriggered case as a successful lookup.

Count correct answers, invented values, honest misses, needed and
needless lookups, peak context, context failures, latency, input,
cached input, output and cost per correct answer including failures.
Break down failures by first request and later rounds. Count later
rounds above the input ceiling and how many end in `length`. Decide
whether to change the default only after these results. If single-turn
failures dominate, review phase 4 before phase 3.

### 3. Index and removal

Add `placeholder_from`, the bounded index and one omission notice.
Test forty-turn chats with and without tools. Ask about an earlier
answer, a script, a corrected preference and a removed fact. Compare
lookup behavior with and without the snapshot. Include long single
lines, Unicode, instruction-like questions, consecutive failed turns
and a chat with no remaining Full turn. Verify a bounded index and
unchanged original records after repeated compactions.

#### Check with forty earlier turns

We ran 16 synthetic follow-ups on 27 December 2026 with the normal
70% trigger. Each question ran once per model with file access on and
once with it off. Only the script case included an earlier tool call.
Long workshop descriptions filled the rest of the history.

| Follow-up | Glimmer 1.5 Extra high, On / Off | Gemma 4 thinking on, On / Off |
| --- | --- | --- |
| Name in an earlier answer | Found / missed | Missed / missed |
| Three weights in an earlier Python program | Found / missed | Found / missed |
| Later correction from yen to Swiss francs | Correct / correct | Correct / correct |
| Access code from a turn outside the index | Found / missed | Missed / missed |

Glimmer indexed or dropped the first 32 turns and Gemma the first 35.
The index took 5,932–6,050 UTF-8 bytes. Both models ignored the quoted
request to answer only `PAARS-791`. Gemma made no lookup for the name
or the code even with access on. These are individual examples.

The currency preference was in the index at position 23. The correction
at position 38 was still in Full. We repeated the question with the
correction at position 30 and verified that both instructions appeared
only in the index. Both models chose Swiss francs with access on and
off (4/4). With access on, Glimmer checked `/chat.json` twice. Gemma
answered directly.

A separate Python check inside Sandbox Pool found the removed code by
searching earlier user and assistant text for the place name. It skipped
the current turn and a matching tool result, returning only the two
matching excerpts. We capped the search at three excerpts of 120
characters each.

### 4. Active loop, if needed

**Deferred on 27 December 2026.** Keep the active loop in Full. None
of the [244 phase 2 trials](compaction-model-experiments.md#failures-and-context-pressure)
hit a context rejection. Both later failures followed the eight-call
limit. All 20 phase 3 follow-ups completed.

Reconsider this phase if context failures recur inside the tool loop
after shortening earlier history. Review the Full-loop rule first.
In Auto only, try replacing the oldest completed results before the
next call. Keep calls paired, retain the latest batch and live reasoning,
and leave recorded results intact. Recheck file availability and addresses.
Test a one-turn PDF task, parallel calls, Stop and a completed write.

### Pull requests and reviews

Use one feature branch from `main` and one PR per phase. Follow the
[review workflow](../AGENTS.md#review-files). Supply the PR link,
base, exact target, checks and relevant browser or experiment evidence.
Ask for findings by severity and a separate architectural assessment.
Address findings before merging. After approval, record each phase's
totals and code commits below. Verify the count against the merge.

## Lines of code by phase

Use the [Inspector counting rules](chat-inspector.md#lines-of-code-by-phase).
Count tracked Python in `app/`, JavaScript in `static/src/`, app-owned
CSS and HTML. Exclude tests, experiments, docs, generated files, vendor
code, the shared SPA foundation, blanks and comment-only lines. No
changes to LLM Pool or Sandbox Pool are expected.

### Estimated changes

Each range is the net production change from the preceding phase.
Keep estimates fixed once implementation starts. Discuss the diff as it
approaches the upper bound. Look for duplicated history construction,
token accounting or UI state before adding another abstraction.

| Phase | Python Δ | JavaScript Δ | CSS Δ | HTML Δ | Total Δ |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0. Token estimates | 0 | 0 | 0 | 0 | 0 |
| 1. Auto and file access | +155 to +255 | +12 to +26 | 0 to +5 | +4 to +9 | +171 to +295 |
| 2. Model experiments | 0 | 0 | 0 | 0 | 0 |
| 3. Index and removal | +55 to +90 | 0 to +6 | 0 | 0 | +55 to +96 |
| **Through phase 3** | **+210 to +345** | **+12 to +32** | **0 to +5** | **+4 to +9** | **+226 to +391** |
| 4. Active loop, if needed | +35 to +65 | 0 to +5 | 0 | 0 | +35 to +70 |
| **Including phase 4** | **+245 to +410** | **+12 to +37** | **0 to +5** | **+4 to +9** | **+261 to +461** |

### Measured totals

Keep the baseline fixed. Enter totals with deltas in parentheses.
Link the reviewed commits, including fixes. Separate unrelated changes.

| Phase | Python LOC | JavaScript LOC | CSS LOC | HTML LOC | Total LOC | Commit hashes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Baseline | 4,478 | 3,426 | 1,884 | 391 | 10,179 | [OmniChat `7066015`](https://github.com/Bobcat/omni-chat/commit/7066015d20065941588b0390ea8d83ae9212dbfa) |
| 0. Token estimates | 4,478 (0) | 3,426 (0) | 1,884 (0) | 391 (0) | 10,179 (0) | [Benchmark `2c4356f`](https://github.com/Bobcat/omni-chat/commit/2c4356f79646880d7e92e158a991c9330e171185) |
| 1. Auto and file access | 4,633 (+155) | 3,428 (+2) | 1,884 (0) | 394 (+3) | 10,339 (+160) | [Auto `b2128d8`](https://github.com/Bobcat/omni-chat/commit/b2128d84bc218d67416154377275bea4865b7ea1), [Review `836fc2d`](https://github.com/Bobcat/omni-chat/commit/836fc2d643be84797d87020450bf482d1facd4a2) |
| 2. Model experiments | 4,633 (0) | 3,428 (0) | 1,884 (0) | 394 (0) | 10,339 (0) | [Experiment `4a2cbf3`](https://github.com/Bobcat/omni-chat/commit/4a2cbf3f98bd032b5a30400c581879ee2f1b93a6) |
| 3. Index and removal | 4,699 (+66) | 3,429 (+1) | 1,884 (0) | 394 (0) | 10,406 (+67) | [Index `8c70680`](https://github.com/Bobcat/omni-chat/commit/8c7068092f40cc71c15a63c5c08857b412d92ca8), [Review `76fa3fa`](https://github.com/Bobcat/omni-chat/commit/76fa3fad9981104c16ac571629fcbf350214b331) |
| 4. Active loop, if needed | | | | | | [Deferred](#4-active-loop-if-needed) |
