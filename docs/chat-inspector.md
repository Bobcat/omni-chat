# Chat Inspector and context settings

A reply can show a total without showing the calculation. When the
user asks a follow-up question, **Tool history** controls how much of
the calculation OmniChat sends automatically. **Transcript access**
controls whether Python and Bash can look it up in `/chat.json`.

With **None + On**, the next request includes the visible answer and
the tools can look up the calculation when the snapshot is available.
With **Full + Off**, the model receives the original tool exchange and
the sandbox has no `/chat.json`. Both choices leave the saved conversation
intact.

**Inspect** opens one reply beside the chat. Start with **Request** in
round 1 to see what OmniChat sent before the model took any action.
Switch to **Response** to see what came back. **Turn** shows what OmniChat
kept, including the results of tools it ran.

```text
                            One user turn
                                  │
                 ┌────────────────┴─────────────────┐
                 │                                  │
          Saved chat record                  Live exchange
           SQLite · ChatTurn              OmniChat ↔ LLM Pool
                 │                                  │
                 │                         ┌────────┴────────┐
               Turn                     Request           Response
                 │                         └────────┬────────┘
             turn.json                         trace.json
         After reopening             While this chat stays open
```

A **turn** starts with a user message. A **round** is one model call
and any tools it requests. One turn can contain several rounds. The
Inspector shows the exchange at the LLM Pool API. A provider adapter
or model template can transform it further downstream.

## Design

### Access and scope

The local listener and the public site offer the same Inspector,
settings, actions and JSON fields. Test both profiles in every phase.

| Feature | Where it appears | Scope |
| --- | --- | --- |
| Settings → New chats | Desktop and mobile | Defaults for future saved chats in this browser |
| Recent chats → ⋯ → Chat settings | Desktop and mobile | Future text and voice turns in the selected chat |
| Inspect beside Copy | Desktop with `?dev` | One reply, including a failed or interrupted reply |
| Delete last turn | With `?dev`, when the chat is idle | The most recent saved turn |
| Files | Desktop and mobile where chat files are enabled | Current uploads and generated files |

`?dev` reveals controls and requests a capture. Anyone can add it to
a URL. The server checks ownership, expiry and permissions on every
operation. Keep origin checks on writes and the existing download
protections. Never grant a new permission based on a query parameter.

Public visitors can select loaded local models. Remote models and
loading or unloading models remain restricted to the direct local
listener. Keep existing file permissions, quotas, queue priorities,
privacy confirmation and retention rules. Temporary Chat keeps its
current settings and behavior throughout this project.

### One Inspector, three views

On desktop, dock one panel on the right. Keep the conversation and
composer visible. The panel and chat scroll independently. Mark the
selected reply with an accent line and expose the selection to assistive
technology. Selecting a different reply updates the open panel.

```text
┌────────────────────────────────────┬──────────────────────────────────────────┐
│ Chat                               │ Files   Inspector                      × │
│                                    │                                          │
│           Hoeveel geld staat open? │ Turn 2                   ‹ Round 1 of 2 ›│
│                                    │ Qwen 3.8 27B · Minimal · Thinking off    │
│  Activity · 3 tool calls           │                                          │
│  Er staat € 91.763,57 open.        │ Turn    [Request]    Response            │
│                                    │                                          │
│        Welke categorie staat       │ Tool access to /chat.json                │
│        bovenaan?                   │ On · Available · 184,320 bytes           │
│                                    │                                          │
│ ▌Hardware, met € 27.438,45.        │ ▸ System prompt            ▸ Tools (3)   │
│  Copy   Inspect                    │ ▸ Earlier turns (1)                      │
│                                    │ ▸ Context · system    Server clock       │
│                                    │ ▾ User                                   │
│                                    │   Welke categorie staat bovenaan?        │
│                                    │                                          │
│                                    │ Input 4,812 · Cached 3,904 · Output 687  │
│  Message OmniChat                  │                                          │
│  +                    Qwen 3.8  ↑  │ Raw JSON    Copy JSON    Download trace  │
└────────────────────────────────────┴──────────────────────────────────────────┘
```

The sketch uses illustrative values. Hide the Files tab until Files is
available. Opening Files alone requires no selected reply or developer
mode. Keep the selected reply when switching tabs in the same chat.

| View | Source | What the user can inspect |
| --- | --- | --- |
| Turn | One [saved turn](chat-transcript.md#the-chatjson-format), fetched on demand | Question, attached names, model, time, answer, retained reasoning, calls, results, timings and outcome |
| Request | Selected fields from the actual outbound request | Instructions, ordered messages, tool definitions and model settings for this round |
| Response | Selected fields from the incoming stream | Returned text, reasoning when supplied, structured calls, finish reason, usage and timing for this round |

Open **Request · Round 1** when a capture exists. After reopening a
chat, open **Turn** and mark the other views **Trace unavailable**.
The same applies to a saved spoken turn. Text requests can supply a
live capture. Voice uses the existing playback and storage rules.

Keep Inspect available when a reply has no answer text. Place it next
to the failure or activity row. If saving failed but a capture arrived,
keep Request and Response and mark Turn **Not saved**. If neither source
exists, explain that inspection is unavailable. Never borrow a nearby
turn's data.

**Turn** covers the whole turn. Group its contents by round. Show
incomplete calls, known outcomes, file changes and any gaps in retained
reasoning. Read the stored record even when the current history mode
is None. The [reasoning limit](chat-transcript.md#reasoning) applies
to the saved turn. A live response can contain more.

**Request** and **Response** share a round selector. Preserve the
selected side and the expanded state of System prompt and Tools as the
user changes rounds. Disable the arrows at the ends. Show the selected
round's model, history mode, thinking setting, transcript status and
measurements. Use the actual setting sent to the pool. Show **Default**
when a captured request omits a setting and **Unknown** when the
information is missing from an older record.

Close with × or Escape. Restore focus to the opener and keep the
selected reply in view as the chat reflows. Preserve the draft, pending
uploads and the user's sidebar preference. Use the available width to
decide whether the two panes fit. On narrow screens omit Inspect and
skip new live captures. Files can open full screen there. A mobile
Inspector is outside this project.

### Following a tool call

Suppose Python ran `print(100 * 10)` in round 1 and the model answered
“Dat zijn 1.000 rijen.” in round 2.

```text
Request 1    User asks for the row count. Python is offered.
Response 1   Assistant calls run_python with ID c1 and the program.
Turn         OmniChat executes c1 and records {"stdout":"1000\n"}.
Request 2    The assistant call and the tool result for c1 are present.
Response 2   Assistant answers “Dat zijn 1.000 rijen.”
```

The result belongs to the tool execution. It first reaches the model
in Request 2. If the user stopped after the call, Turn can contain a
result that no subsequent request ever carried.

Keep **System prompt** and **Tools (n)** above the message list. The
count is the number of definitions offered in that request. A separate
call count refers to calls in the displayed messages. Three offered
tools and zero calls is a normal combination.

- Display `instructions` exactly once. Keep separate system messages in
  their original positions. When OmniChat folds the clock and upload
  notice into `instructions`, show them there. Preserve the captured
  boundaries. Never split text by looking for familiar prompt wording.
- Collapse a long earlier history into an expandable group. Keep the
  current question and the selected round's new messages easy to find.
  Use known turn boundaries from request assembly. Preserve the exact
  order in the expanded list and JSON.
- Expand a tool call to see its arguments and code with line breaks.
  Match results within their original exchange. Call IDs can recur in
  different turns. Keep rejected or unmatched calls visible on their own.
- Show measured input, cached input, output, context window and timing
  when supplied. Cached input is part of input. A missing measurement
  is **Unknown**. A measured zero is **0**.

Use compact labels on neutral rows. Check both Warm and Cool palettes
in Light and Dark, including System changes. Keep labels readable
without color.

| Label | Color | Meaning |
| --- | --- | --- |
| System | Gray | Instructions or a general system message |
| User | Blue | A user message |
| Context · system | Green | A clock or upload notice identified by the request builder |
| Assistant | Purple | Model text or a structured call |
| Tool | Orange | A tool result |

Context is a display label. Preserve the original role in JSON. Fall
back to the recorded role when the purpose is unknown.

### Capture once at the pool boundary

Today the [LLM Pool client](../app/upstreams/llm/client.py) can retain
the outbound body and raw stream lines. The [text route](../app/main.py)
only enables this for direct local `?dev` requests. Replace the two
[inline trace blocks](../static/src/workflows/chat/pool-trace.js) and
the browser's raw transport feed with one Inspector contract for both
profiles. Keep ordinary replies and chat history small.

Capture the final outbound fields after any system-message merge.
Read the response in the existing stream parser, before chat rendering
or filtering. Retain the selected fields in model order. The server
applies one explicit field list before sending anything to the browser.

| Source | Keep |
| --- | --- |
| Request | Model, instructions, messages, offered tools, decoding settings, thinking or reasoning effort, streaming and parallel-call settings when present |
| Response | Text and reasoning deltas, completion text or reasoning when supplied, structured calls, finish reason and the existing [round metrics](chat-transcript.md#the-chatjson-format) |
| Inspection metadata | Round number, history mode, transcript preference and availability, known message boundaries, completion state and safe error code |

Preserve the model-facing strings, including JSON strings in arguments
and tool results. Select fields inside structured events too. Exclude
transport headers, credentials, queue keys, raw error bodies, stack
traces, unrecognized event fields and internal diagnostics. A guest
error already sent as part of a tool result belongs to that result.
If a capture cannot be decoded, mark it incomplete. Never substitute
the original transport log.

The readable Response joins text fragments in order. When a completion
repeats streamed reasoning, show the reasoning once. A failed stream
may have returned only a prefix. Identify it as partial. Preserve the
distinction between a prepared request, a response received and a
failure before any response.

Keep annotations outside the payload. A `trace.json` download contains
an `exchanges` array in round order. Each response event uses the stream
event name as its `type`. This excerpt shows one exchange from round 2
of the row-count example. The tools have closed. The excerpt omits
`instructions`, which includes the clock in this request.

```json
{
  "round": 2,
  "metadata": {
    "mode": "minimal",
    "transcript_access": true,
    "transcript": {"state": "no_eligible_tools"}
  },
  "request": {
    "messages": [
      {"role": "user", "content": "Hoeveel rijen zijn 100 batches van 10?"},
      {
        "role": "assistant",
        "content": "",
        "tool_calls": [
          {
            "id": "c1",
            "type": "function",
            "function": {"name": "run_python", "arguments": "{\"code\":\"print(100 * 10)\"}"}
          }
        ]
      },
      {"role": "tool", "tool_call_id": "c1", "content": "{\"stdout\":\"1000\\n\"}"}
    ]
  },
  "response": {
    "events": [
      {"type": "response.output_text.delta", "delta": "Dat zijn 1.000 rijen."},
      {"type": "response.completed", "finish_reason": "stop"}
    ]
  }
}
```

**Capture lifetime.** On desktop with `?dev`, capture each regular text
request even before the user opens the panel. Match it to the reply by
chat ID and request ID. When the server confirms the save, use the
returned turn ID to fetch Turn. Two identical questions in the same
chat must still open their own exchanges.

Keep captures in memory for the open chat. Never put them in SQLite,
`chat.json`, browser storage or logs. Release the server copy when the
request ends. Render only the selected content. Clear the selection
and captures on chat change and discard late responses.

The current stream delivers its trace near the end of the reply. A
disconnect or Stop can prevent delivery. A saved turn remains useful
in that case. Status recovery must never fabricate the missing exchange.

A long request can repeat most of a chat in several rounds. Bound the
server capture per turn and browser retention per open chat. Measure
representative traces in phase 1 and record the chosen byte budgets
before enabling capture. If the next complete exchange cannot fit,
mark the gap. Evict the oldest traces first in the browser. Losing
inspection data must never fail a reply or alter the model request.

**Raw JSON and downloads.** Make the export scope visible beside the
actions. In Turn, Raw JSON, Copy JSON and Download JSON use the same
`turn.json` object as `turns[i]` in `chat.json`. In Request and Response,
offer the selected side of the current round for raw viewing and
copying. Label the full download **Download trace.json**. It contains
the selected turn's ordered exchanges, with metadata alongside each
request and response. Label live data **Selected fields**. Export only
what the current owner can inspect.

Render all message text, code, arguments, URLs and filenames as inert
text. Keep Markdown, HTML execution and automatic link previews out of
the Inspector. Serve sensitive data with `Cache-Control: no-store`.
Use explicit user actions for copying and downloading. Explain in
**Privacy & data** that an inspection or download can include programs,
file excerpts, results and model reasoning. A user can include sensitive
data in a message even when transport credentials are excluded.

### Two settings for a saved chat

**Tool history** is the label for the existing history mode. Use the
same four radio buttons and the same switch in both places. Keep each
explanation beside its control.

| Tool history | Explanation | Example from the row-count turn |
| --- | --- | --- |
| None | Keep the question and answer. | “Dat zijn 1.000 rijen.” |
| Minimal | Add tool names and outcomes. | Prefix the answer with `[Tools used: run_python (succeeded)]` and a blank line. |
| Placeholder | Include calls and arguments. Replace each result with its status. | Keep `c1` and the full program. Send `[Tool succeeded. Result omitted.]` as the result. |
| Full | Include calls, arguments and recorded results. | Keep `c1`, the program and `{"stdout":"1000\n"}`. |

**Transcript access** · Allow Python and Bash to read this chat's
`/chat.json`. It can include earlier tool results and reasoning missing
from the model request.

```text
Settings → New chats                   Recent chats → ⋯ → Chat settings
Browser defaults                       Saved with this chat
          │                                       │
          └── copied once at chat creation ───────►│
                                                  │
                                      Start of text or voice turn
                                                  │
                           ┌──────────────────────┴────────────────────┐
                     Tool history                              Transcript access
                  Build earlier history                   Check each model round
```

**New chats.** Add a section beside Appearance on desktop and a New
chats page in the mobile settings sheet. Use “New chats only. Existing
chats keep their settings.” Store the pair per browser origin. Local
and public URLs have separate browser storage. Until the user saves
a preference, use the server's `tool_history_mode` and start access
On only when the server and profile permit it. The current deployment
starts at **None + On**.

**Chat settings.** Replace the sidebar × with an options button named
“Options for [chat title]”. Opening it leaves the active chat in place.
Put Chat settings first and Delete chat last, separated visually. Show
the selected title and “Applies from your next message.” Opening another
chat's settings must not replace the current draft. Keep the existing
whole-chat confirmation and update the sidebar instructions in Privacy
& data.

**Save** applies both values together. **Cancel** changes neither.
Provide keyboard navigation, visible focus, switch state and associated
descriptions. On mobile, Back returns to the preceding settings page.
Reuse the controls and field descriptions across both layouts.

### Which values apply

1. Copy the pair into SQLite when the server creates the saved chat.
   An empty composer can exist before a chat ID does. Changing defaults
   never edits a chat that already has an ID.
2. Seed existing chats once from the previous server settings during
   the schema update. Preserve existing turns and files. Keep this
   upgrade outside normal startup. Older turns keep their recorded
   mode and show **Unknown** for metadata they never recorded.
3. At the start of **each** saved text or voice turn, read the chat's
   current pair once. Read it again for the next utterance on the same
   voice connection. A save from another tab cannot change a running
   turn. Reloads and model switches preserve the pair.
4. Apply the selected mode to all eligible earlier turns using the
   [existing history rules](chat-transcript.md#model-context). The mode
   stored on an earlier turn describes its own request. It does not
   determine how that turn appears in a later request.
5. Keep the active loop in Full in every mode. Keep the existing
   reasoning, interruption, failure and result-shortening rules. The
   model never receives Inspector metadata as extra prompt text.

The browser can request less access than the server permits. It cannot
grant access. When the server or profile blocks access, disable the
switch, explain why and preserve the saved preference. Keep
`sandbox_chat_json` as the server-wide upper bound. Turning access Off
leaves ordinary uploads, generated files, saved records and inspection
available. Turning it back On also makes turns recorded while Off
eligible for later snapshots.

### Transcript availability in each round

Show the preference for the turn and the actual outcome for the selected
round. **On** can coexist with **Unavailable**. Evaluate these conditions
in order at the same point where the controller prepares the snapshot.

| First match | Inspector | Snapshot and model instructions |
| --- | --- | --- |
| Preference Off | Off | Skip serialization and both notices |
| Server or profile blocks access | Unavailable · server or profile | Skip serialization and both notices |
| No offered tool can read chat files | Unavailable · no eligible tools | No snapshot or transcript notice |
| Formatted snapshot exceeds 8 MiB | Unavailable · over 8 MiB | Only the existing size-limit notice |
| Snapshot fits | Available · exact byte count | Existing availability notice and one read-only snapshot for eligible calls |

Use `off`, `server`, `profile`, `no_eligible_tools`, `too_large` and
`available` as recorded states. Missing data stays unknown. Store
`transcript_access` once on the turn and `transcript` on each round.
Include `bytes` only for `available`. Reuse the length of the prepared
bytes. Share the same facts with the live Inspector.

For example, round 1 can offer three tools and prepare 184,320 bytes.
If tools close before round 2, the preference stays On, the tool
count becomes zero and the reason is `no_eligible_tools`. Show the
actual instructions in both rounds. A reference to files in the
prompt does not prove that the pool received a tool definition.

Keep the existing [snapshot timing](chat-transcript.md#read-only-chatjson-in-the-sandbox).
The file includes earlier turns, even failed ones, their recorded results
and retained reasoning, the current question and completed rounds of
this turn. Prepare it before adding the current round. Later snapshots
can include earlier rounds' metadata. The current file never needs to
describe its own size. Keep live captures out of the record.

**Available** means the file was ready. It says nothing about whether
a tool ran or read it. Its byte size consumes no model context by
itself. The notice and any text a tool returns do. Without a snapshot,
send `chat_size = 0`. Keep the normal file instructions and the
permissions on `/input/` and `/output/` unchanged.

### Delete the last turn

With `?dev`, show **Delete last turn** on the latest saved user
message when the chat is idle. Reveal the × on hover or keyboard focus
and keep it visible on touch. Include failed and interrupted turns.
An unsaved reply has no stored turn to delete.

> **Delete last turn?**
>
> Delete your message and the reply? Files in this chat will stay as
> they are.
>
> Cancel · Delete

Send the identity of the selected turn. Check the owner, expiry and
idle state again on the server. Serialize the operation with admission
of new turns and with file changes. An active reply, voice connection,
pending playback or a send already claimed blocks deletion. In one
transaction, verify the expected turn is still last and delete only
that record. Return a conflict when the chat changed. Refresh the
selection and require a new confirmation.

A stale tab must never delete a replacement turn. The current SQLite
`INTEGER PRIMARY KEY` can reuse the largest ID after deletion. Use
non-reused turn IDs for saved chats, for example `AUTOINCREMENT`, and
preserve existing IDs during the schema update. Display turn numbers
by conversation order. Keep database IDs out of `turn.json`.

For a deleted browser turn, keep its request ID sealed against late
retries under the existing [recovery rules](chat-transcript.md#recovery-and-retries).
Keep no message content in that marker. Charge it to the existing
attempt budget. A delayed POST with the old ID must never run tools
again. A deliberate repeat gets a new ID.

After commit, remove the turn from the live conversation before another
reply starts. Discard its inspection data and any pending fetch for it.
Recompute the visible conversation from the remaining turns. A future
request and a future `/chat.json` must both omit the deleted turn.

Restore the question into an empty composer. Preserve any draft and
pending uploads. Never resend or re-upload automatically. Files keep
their current contents, including overwrites and any copies of earlier
chat data. Deletion cannot recall a download or a capture already
delivered to another tab.

Allow repeated deletion down to zero turns. Keep the empty chat, its
model, both settings and its files. Clear its derived title when the
first question disappears. Show **New chat** until the next saved turn
supplies a new title.

### Files in the same panel

Open **Files** from a folder button in the chat header. Show two groups,
**Uploads** (`/input/`) and **Generated files** (`/output/`). List actual
files by relative path, including output subdirectories. Show a download
action per file. Use the same panel on desktop and a full-screen dialog
on mobile. Show an empty state without creating a chat just to list it.

List the current [chat filesystem](persistent-chat-filesystem.md#how-a-saved-chat-finds-its-files).
A turn's upload names describe what the user attached then. The Files
tab shows what is on disk now. It can contain `/input/chat.json` or
`/output/chat.json`. The reserved `/chat.json` and `/tmp/` never appear.

Fetch names and sizes on open. Refresh an open list after uploads,
published tool writes and uncertain file outcomes. Refresh on return
to the tab. Ignore late responses from a previously selected chat.
Read directory metadata under the chat lock without loading file
contents. Recheck access and open the current file at download time.
If it disappeared, refresh the list and explain why.

Reuse the [output download protections](persistent-chat-filesystem.md#downloads)
for input downloads. Keep ownership, path validation, regular-file
checks, attachment headers, streaming, quotas and timeouts. Never open
a host path supplied by the browser. No previews, file parsing, file
edits or extra file versions are needed.

### Browser and API boundaries

Keep shell composition in [app.js](../static/src/app.js) and HTTP
contracts in [api-client.js](../static/src/api-client.js). The
[chat workflow](../static/src/workflows/chat/index.js) owns the panel,
reply selection and capture lifetime. The [settings workflow](../static/src/workflows/settings/index.js)
owns New chats and mobile navigation. Share the pair of controls with
Chat settings. Reuse the current dialog, theme and focus behavior.

In the table below, `…` stands for `/api/conversations/{chat_id}`.

| Operation | Contract |
| --- | --- |
| Discover defaults | Add the defaults for saved chats and the effective access restrictions to `GET /api/models`. Keep preference and permission separate. |
| Create a saved chat | `POST /api/conversations` accepts the initial pair with the selected model. Return the saved pair on creation and reopen. |
| Inspect a text exchange | The existing `POST …/messages?dev` stream carries the selected exchanges beside the normal reply events. Keep the regular stream unchanged. |
| Inspect a saved turn | `GET …/turns/{turn_id}` returns one owned turn. Avoid sending all records when opening a chat or its settings. |
| Edit this chat | `GET …/settings` reads the pair for a sidebar entry. `PUT …/settings` validates and saves both values together. |
| Delete last turn | `DELETE …/turns/{turn_id}` succeeds only for the expected last turn in an idle chat. |
| List files | `GET …/files` returns metadata for both trees. |
| Download a file | Add `GET …/input/{name}` beside the existing `GET …/output/{path}`. |

Validate the mode and a strict boolean. Return the existing not-found
response for missing, expired or unowned records. Refuse unavailable
file operations even when a caller constructs the URL manually. Keep
the [guest inactivity rules](persistent-chat-filesystem.md#retention-and-privacy).
Opening an Inspector or listing files must not keep an abandoned chat
alive.

### Comparing the eight combinations

Use one saved first turn with a known tool call and result. Keep the
model, thinking setting, instructions, prior turn and files fixed. Use
a controlled reply for automated checks. A live model can choose to
read a file, skip a tool or answer incorrectly.

| Tool history | Access Off | Access On |
| --- | --- | --- |
| None | Conversation text | Same history + readable transcript |
| Minimal | Text with ordered outcomes | Same history + readable transcript |
| Placeholder | Calls, arguments and status placeholders | Same history + readable transcript |
| Full | Calls, arguments and original results | Same history + readable transcript |

This table assumes eligible tools and a snapshot within the size
limit. Compare the first request of the follow-up turn. Within a pair,
the earlier messages must match. Allow for the clock and the transcript
notice. Confirm the snapshot independently with a fixed sandbox call.
The model's answer alone cannot establish what it received or read.

For a manual check, use the local `uitgaven_1000.csv` test fixture.

1. Upload it and ask “Hoeveel geld staat nog open?” Keep this first
   turn. Check that the recorded call actually read the CSV. The
   reference is **229 open invoices totaling € 91.763,57**.
2. Select None + Off and ask “Bij welke categorie staat het meeste
   geld nog open, en hoeveel is dat?” Inspect Request 1 and save the
   trace before deleting the follow-up. The reference is **Hardware,
   28 invoices totaling € 27.438,45**.
3. Check Files, switch access On and repeat the question. Repeat each
   pair for Minimal, Placeholder and Full. If a run changed the files,
   restore the fixture before comparing runs.

The [earlier transcript experiments](chat-json-experiments.md) also
provide controls where the answer is already visible. Count unnecessary
lookups separately from correct answers.

### Outside this project

Leave the mobile Inspector, Temporary Chat controls, live voice capture,
whole-chat export, compaction, prompt tuning and model management for
separate work. Keep the existing LLM Pool and Sandbox Pool protocols.
This project needs no new model tool.

## Implementation phases

Review this design before implementation. Each phase delivers a usable
change on both profiles. Check its box after approval and merge.

- [ ] **1. Desktop Request and Response** — inspect a captured text reply.
- [ ] **2. Saved Turn** — inspect the record after reopening a chat.
- [ ] **3. Chat settings** — choose both values for new and existing chats.
- [ ] **4. Transcript status** — explain availability in each round.
- [ ] **5. Delete last turn** — repeat a question against the same history.
- [ ] **6. Files** — list and download current inputs and outputs.

### 1. Desktop Request and Response

Replace the inline trace with the desktop panel. Apply the server field
selection on both profiles from the start. Add round navigation, prompt
and tool expansion, ordered messages, readable responses, metrics, raw
views, copy and trace download. Keep saved turns unchanged. Update the
privacy explanation.

Check local and public sessions with and without `?dev`. Compare the
capture with the request and response from a controlled pool. Test
separate and merged system messages, reused call IDs in earlier turns,
parallel calls, repeated reasoning, partial output, missing metrics,
HTTP errors and no answer text. Inject extra fields and sensitive
transport values. Check that they never reach the browser or a download.

Measure capture size and peak memory on long chats. Exercise eviction,
Stop, disconnect, reload, switching chats and resizing. Test keyboard
navigation, long code, hostile markup, focus and independent scrolling.
An ordinary send must have the same model payload with inspection on
and off.

### 2. Saved Turn

Fetch one owned record on demand. Add Turn and `turn.json`. Reuse the
message, tool and metric rendering from phase 1. Handle saved voice
turns, failed saves and missing traces.

Compare the download with the matching `turns[i]`. Verify reasoning
gaps, errors, incomplete calls, shortened results and interrupted
playback. Reopen after restart. Test a stale fetch, a different guest,
a turn from another chat and an expired owner. Check that ordinary
history still uses the browser summary.

### 3. Chat settings

Add the browser defaults, sidebar menu, per-chat persistence and the
shared controls. Apply the pair at the start of each text and voice
turn. Prepare the one-time schema update for existing chats and stable
turn IDs. Check it on a copy of the preceding schema. Preserve chat
ownership, existing IDs, attempts and files. Document the deployment
step in the PR. No reset of the live store.

Create A under None + On. Change the defaults to Minimal + Off and
create B. Change only A's mode to Full. After reload and a model switch,
expect A to use Full + On and B to use Minimal + Off. Test Cancel, a
mobile Back action, disabled access, two tabs and two utterances over
one voice connection. Run the eight combinations with a fixed result.
Check that Temporary Chat still follows its existing rules.

### 4. Transcript status

Expose the one decision that already prepares the snapshot. Record
the turn preference, round state and byte count. Show these in Turn
and the live exchange. Preserve older records without inventing state.

Test Off, server and profile denial, no eligible tools, exactly 8 MiB
and one byte over. Cross the limit in a later round. Check that Off
skips serialization, same-round calls see identical bytes and the
prompt matches availability. Keep System prompt expanded while moving
from three tools to zero. Verify that turning access back On can expose
a result recorded while Off.

### 5. Delete last turn

Add confirmation, the conditional delete and draft restoration. Keep
the saved record, live history, recovery and selected reply consistent.

Race deletion with another tab, an upload, playback and a late send.
Delete, replace, then try the stale delete again. Verify a sealed request
ID cannot run twice. Delete down to zero turns, reopen the empty chat
and send again. Preserve files, pending input and settings. Check the
next request, source labels and `/chat.json` for stale turn content.

### 6. Files

Add the folder button, current file list and input downloads. Reuse the
desktop panel and support the mobile file dialog. Complete the manual
comparison with the invoice fixture.

Test a full tree without reading file bodies for the listing, nested
outputs, empty replacements, missing files, duplicate names across
trees, unauthorized paths, expiry and disabled file access. Verify
that an upload called `chat.json` downloads its own bytes. Check Files
after deleting the last turn. Test narrow screens without `?dev` and
confirm that no mobile Inspector or live capture appears.

### Pull requests and reviews

Use one feature branch from `main` and one PR per phase. Follow the
[review workflow](../AGENTS.md#review-files). Supply the PR link,
base and exact commit, changes to the user experience, automated checks
and browser evidence. Show the relevant states on desktop and mobile
and record which profile was tested.

Ask for concrete findings by severity and separate design suggestions.
Check user-visible behavior and the data that crossed the API boundary.
Address findings before merging. After approval, record the totals,
the reviewed code commit and any follow-up fixes in the table. Verify
the counts against the merge before starting the next phase.

## Lines of code by phase

Keep the [previous counting rules](chat-transcript.md#lines-of-code-by-phase)
for application Python and JavaScript. Count the app's own CSS and HTML
separately so layout work is visible. This table covers OmniChat only.

| Column | Tracked files |
| --- | --- |
| Python | `app/**/*.py`, excluding generated `tts_pb2.py` |
| JavaScript | `static/src/**/*.js`, excluding `static/src/vendor/` |
| CSS | `static/app.css` and app-owned stylesheets under `static/src/` |
| HTML | `static/index.html` and app-owned HTML under `static/src/` |

Exclude tests, vendor code, generated files, the shared SPA foundation,
blank lines and comment-only lines. Count a line with code and a comment
once. Keep unrelated changes separate. The previous table included
Sandbox Pool and excluded CSS and HTML, so its grand total differs.

### Estimated changes

Each range is the **net change** from the preceding phase. Keep these
estimates fixed. Discuss the diff as it approaches an upper bound.
Check for duplicate renderers, repeated state or avoidable API fields
before adding more code. Keep access and recovery checks intact.

| Phase | Python Δ | JavaScript Δ | CSS Δ | HTML Δ | Total Δ |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1. Desktop Request and Response | +65 to +125 | +155 to +265 | +100 to +175 | +16 to +32 | +336 to +597 |
| 2. Saved Turn | +20 to +40 | +55 to +95 | +12 to +26 | 0 to +5 | +87 to +166 |
| 3. Chat settings | +55 to +95 | +95 to +160 | +45 to +85 | +26 to +48 | +221 to +388 |
| 4. Transcript status | +18 to +40 | +12 to +25 | +4 to +12 | 0 to +4 | +34 to +81 |
| 5. Delete last turn | +35 to +65 | +35 to +60 | +10 to +24 | +8 to +16 | +88 to +165 |
| 6. Files | +55 to +95 | +45 to +85 | +35 to +65 | +8 to +20 | +143 to +265 |
| **All phases** | **+248 to +460** | **+397 to +690** | **+206 to +387** | **+58 to +125** | **+909 to +1,662** |

Python and JavaScript account for **+645 to +1,150** lines. The first
phase includes the common public and local field selection, removes
the old inline viewer and builds the panel reused by later phases.
The biggest uncertainties are response presentation and the layout
on smaller screens.

### Measured totals

Keep the baseline fixed. After each phase, enter the new totals with
net changes in parentheses. Link the code commits used for the count.

| Phase | Python LOC | JavaScript LOC | CSS LOC | HTML LOC | Total LOC | Commit hashes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 0. Baseline | 4,209 | 2,719 | 1,612 | 285 | 8,825 | [OmniChat `66017ad`](https://github.com/Bobcat/omni-chat/commit/66017ad5999ca95dc9b2bcd88b1637b7f31257ae) |
| 1. Desktop Request and Response | | | | | | |
| 2. Saved Turn | | | | | | |
| 3. Chat settings | | | | | | |
| 4. Transcript status | | | | | | |
| 5. Delete last turn | | | | | | |
| 6. Files | | | | | | |
