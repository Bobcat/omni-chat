# Model context and tools in OmniChat

OmniChat supports **None**, **Minimal**, **Placeholder** and **Full** for
earlier turns. Text and voice share tool selection and a base prompt.

At the baseline, a Python-only turn without a CSV left the program and
its output in live model history. Adding a web search to the same turn
or restarting OmniChat removed both from the next request.

One server setting controls all earlier turns. Set `tool_history_mode` in
`config/local.json` to `"none"` (the default), `"minimal"`, `"placeholder"`
or `"full"` and restart OmniChat. The server rejects other values at startup.

Every mode keeps the **full exchange within the current turn**. A turn
starts with one user message. A round is one model request within that turn.

Remove upload and file generation features for now. The
[persistent chat filesystem](../persistent-chat-filesystem.md) is a separate
proposal. All four history modes work independently of it.

## What OmniChat sent at the baseline (`1dd019d`)

The [controller](../../app/conversation/controller.py) started with conversation
history, then added a system message with the clock and turn notes, followed by
the new user message. The [LLM client](../../app/upstreams/llm/client.py) sent
instructions and tool definitions separately. For models that could not preserve
the position of system messages, it moved their text into the instructions.

After each batch the controller appended the assistant's text and structured
calls, then one JSON result per call in call order. Later rounds saw every
earlier batch in the turn. Results included any output limits or errors the
tool reported. For remote models the client could also return reasoning needed
to continue the loop. Reasoning never carried over to the next user turn.

### History at the next user message

| Calls in one completed turn | Live model history at the baseline | After restoring a saved chat |
| --- | --- | --- |
| No calls | Conversation text | Conversation text |
| Python, Bash or both, without a selected CSV | Text, calls and results | Conversation text |
| Python or Bash with a selected CSV, even if the program never opened it | Conversation text | Conversation text |
| Web search, CSV creation or audio transcription, alone or mixed with other tools | Conversation text | Conversation text |

Conversation text included visible assistant text between calls. Every call
had to opt in to retention. A preparation error dropped tool history for that
turn. An execution error after successful preparation could remain in history.

[SQLite](../../app/conversation/store.py) recorded text, model, interruption,
file links and tool activity. The UI used activity to show sources and status.
Those records lacked the full calls and results. A browser refresh could
reuse a live server conversation. A server restart rebuilt it from SQLite.

[Live voice](../../app/conversation/live_voice.py) offered only web search.
Voice and text with an MP3 received extra clock, search and citation
instructions. Ordinary text received only the clock value.

## Remove uploads and generated files

Remove file support from saved chats and Temporary Chat before comparing
history modes. This includes both CSV and MP3 uploads.

- **Browser.** Remove the **+** upload button from the [composer](../../static/index.html),
  the hidden file picker and the attachment preview. Remove upload handling,
  file cards, transcript polling and download links from streaming replies
  and restored chats. Keep the microphone and live voice.
- **API and storage.** Remove file and attachment fields, upload, listing,
  job and download endpoints, and the associated storage and session code.
  Remove CSV selection, `/input.csv` and attachment transfers to Sandbox
  Pool. Python and Bash still run in isolation and return text and execution
  status. Scratch files disappear at the end of each call.
- **Tools and prompts.** Remove `create_csv`, its special tool-loop closure
  and `transcribe_audio`. Remove the MP3 job queue integration, background
  summaries and job notes. Drop the planned summary notification.

Stop new submissions and pause background summarization before retiring
the routes. The current worker can send a queued transcript to the remote
model that accepted the job. Account for outstanding jobs before deployment.
Preserve chat text and existing files during removal. Handle any data
migration or deletion separately.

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

### Storage and mode changes

The mode in effect when a turn runs determines what OmniChat saves. All
four modes keep the conversation text, browser activity and ordered tool
outcomes. Placeholder and Full also keep the round boundaries and the
original call IDs, names and arguments. Only Full saves the result bodies.
The [controller](../../app/conversation/controller.py) splits the visible
answer at those boundaries. For voice, it uses the text actually played
in each round. The browser continues to show one answer.

[SQLite](../../app/conversation/store.py) keeps these fields with the turn
until the chat is deleted. There is no separate expiry. Temporary Chat
counts tool data against its session budget and discards it on close or
expiry. The chat and recovery APIs omit the stored exchanges. The local
developer trace still shows the request sent to the model.

Changing the setting leaves saved turns intact. For example, switching
from Full to Placeholder hides result bodies. Switching back restores
them for turns recorded in Full. A turn recorded in Placeholder still
has placeholders in Full. A turn without recorded calls contributes only
text in those two modes. Minimal uses recorded outcomes, including those
saved in None. OmniChat never reconstructs calls from browser activity.

### Local and remote models

Apply the selected history mode identically to local and remote models.
Switching models preserves the mode and the stored turns. This applies
from the first request after a switch, including for turns completed locally.

A remote provider receives conversation text and the active tool loop in
every mode. For earlier turns, Placeholder and Full can send complete
programs and other arguments. Full also sends the original tool results.
The public profile and Temporary Chat remain limited to local models.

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
  {"role": "tool", "tool_call_id": "c1", "content": "{\"stdout\": \"1000\\n\"}"},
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
`exit N` for a completed Bash command with nonzero exit status and
`cancelled` for an explicit cancellation result.
Record the outcome as a structured field when each call finishes. Never
infer it from error text. A sandbox stop at the output limit counts as
`failed`. Truncating output after a normal exit leaves the exit status
intact. For rejected calls, use `unknown_tool` for names outside the turn's
tool set so the model cannot insert arbitrary text into the prefix.

### Interrupted turns

Skip turns that abort before commit, including timeouts.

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

For each turn, the [API](../../app/main.py) checks the connection and applies
any Temporary Chat restrictions. The [tool selector](../../app/conversation/tool_selection.py)
builds the same definitions for text and voice under the same permissions.
The full local set is `web_search`, `run_python` and `bash`. Each turn gets
fresh budgets, even on a long-lived voice connection.

The [base prompt](../../app/prompts.py) covers language, time and how to use
evidence. Tool descriptions explain when and how to call each tool.
The search description asks for short queries without personal details.
Interruption and tool closure rules apply equally to text and voice.
Only voice adds guidance on speech and spoken attribution.

[Search](../../app/tools/web_search.py) numbers sources across the chat.
Each result and its browser entry share the same number, title and URL.
New searches start above the highest saved number, including after a
restart. For older replies without explicit numbers, the position in
that reply's list gives the number the browser displayed.

Keep the same limits on attempts, time and tool closure in every mode.
The server checks access at selection and execution. During these phases,
keep sandbox tools on the direct local listener. The
[later public rollout](../persistent-chat-filesystem.md#access-by-profile)
will support local models only. Preserve the limits, local inference and
session-only storage of [Temporary Chat](temporary-chat-and-limits.md).

### Known limitation with stale citation numbers

Gemma 4 26B passed the
[`no-stale-citations-on-follow-up` evaluation](../../tests/evals/search_grounding_cases.json)
on `9ec9025`. On `2259ca7` it copied `[1]` from an earlier answer in all
three trials, even though the follow-up had no new sources. An explicit
instruction to ignore earlier citation numbers gave the same result in
three more trials. We accept this regression for phase 2.

The instructions allow citations only from the current turn. A model can
still copy an old number. The browser lists only the current reply's sources.
With chat-wide numbering, a copied `[1]` cannot point to a new source numbered
`[7]`. OmniChat leaves the answer text intact, including expressions such as
`array[1]`.

## Implementation phases

**Preparation. Remove uploads and generated files.** Remove the workflows
above and their obsolete settings, flags, tests and setup instructions.
Update the file rules in [AGENTS.md](../../AGENTS.md).
Verify that the **+** button is absent, old routes are unavailable and no file
tools or notes reach the model. Reopen an existing chat. Exercise text,
live voice, Temporary Chat, search, Python and Bash without file services.

1. **Strict None.** Keep only visible conversation text from earlier turns.
   Compare Python alone and Python plus search, live and after restore.
   Only the running loop should contain structured calls and results.
   Remove the default country from search instructions and configuration.
2. **Shared tools and prompts.** Use one selection policy and one base prompt.
   Compare the first requests for text and voice under the same permissions.
   Check exhausted budgets and denials on public and temporary routes.
3. **Minimal.** Store ordered tool names and structured outcomes. Verify
   repeated calls, failures and interruptions live and after restore.
   Test a `failed` result whose error text contains “cancelled” and a
   `cancelled` result with different wording. Compare Minimal with None
   after a calculation where the assistant gave only the number.
4. **Placeholder and Full.** Store the required tool messages separately
   from conversation text. Delete them with the chat. Keep temporary data
   in bounded session memory. Verify all four examples and the interrupted
   batch before and after restore. For each mode, switch from a local model
   to a remote model and back. Verify that the same stored turns produce
   the same history on each switch.
   Search, restart and search again. Verify that numbering resumes above the
   highest saved number and earlier sources cannot be cited as current results.

## Lines of code by phase

After each phase is approved or merged, with or without external review,
record the totals and the corresponding commit hashes. Count Python in
`app/` and `sandbox_pool/` and JavaScript in `static/src/`. Exclude tests,
generated code, blank lines and comment-only lines.

| Phase | Backend LOC | Frontend LOC | Sandbox LOC | Commit hashes |
| --- | ---: | ---: | ---: | --- |
| 0. Baseline | 4,539 | 2,718 | 1,618 | [OmniChat `5c8ff18`](https://github.com/Bobcat/omni-chat/commit/5c8ff18f28dc98e6d067d5d829dbd2623e735768) · [Sandbox Pool `f45cae9`](https://github.com/Bobcat/sandbox-pool/commit/f45cae91fcdb1d3261eeae9ceffa015f2070535f) |
| Preparation. Remove uploads and generated files | 2,889 | 2,454 | 1,618 | [OmniChat `d4e81e4`](https://github.com/Bobcat/omni-chat/commit/d4e81e4bba36e3b4bda25cb3b01f9a5d65f71cdc) · [Sandbox Pool `f45cae9`](https://github.com/Bobcat/sandbox-pool/commit/f45cae91fcdb1d3261eeae9ceffa015f2070535f) |
| 1. Strict None | 2,868 | 2,454 | 1,618 | [OmniChat `e2e6e88`](https://github.com/Bobcat/omni-chat/commit/e2e6e884eac07e2b97b77a2e6954d9bb86dabc09) · [Sandbox Pool `f45cae9`](https://github.com/Bobcat/sandbox-pool/commit/f45cae91fcdb1d3261eeae9ceffa015f2070535f) |
| 2. Shared tools and prompts | 2,799 | 2,454 | 1,618 | [OmniChat `6813f0a`](https://github.com/Bobcat/omni-chat/commit/6813f0a36dd1a6d680985918168093cc10f57562) · [Sandbox Pool `f45cae9`](https://github.com/Bobcat/sandbox-pool/commit/f45cae91fcdb1d3261eeae9ceffa015f2070535f) |
| 3. Minimal | 2,868 | 2,454 | 1,618 | [OmniChat `338fa04`](https://github.com/Bobcat/omni-chat/commit/338fa045671011ebf35e59573f5c8eeaf73ffa07) · [Sandbox Pool `f45cae9`](https://github.com/Bobcat/sandbox-pool/commit/f45cae91fcdb1d3261eeae9ceffa015f2070535f) |
| 4. Placeholder and Full | 2,907 | 2,455 | 1,618 | [OmniChat `7856c3e`](https://github.com/Bobcat/omni-chat/commit/7856c3e80bf412a9680b4bb4a7d0255ec98c2e1b) · [Sandbox Pool `f45cae9`](https://github.com/Bobcat/sandbox-pool/commit/f45cae91fcdb1d3261eeae9ceffa015f2070535f) |
