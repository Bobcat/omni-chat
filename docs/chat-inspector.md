# Chat Inspector and context settings

A reply can show a total without showing the calculation. When the
user asks a follow-up question, **History mode** controls how much of
the calculation OmniChat sends automatically. **Allow access to chat.json**
lets Python and Bash look up details omitted from earlier turns.

With **None + On**, the next request includes the visible answer and
the tools can look up the calculation when the snapshot is available.
With **Full + Off**, the model receives the original tool exchange and
the sandbox has no `/chat.json`. Both choices leave the saved conversation
intact.

**Inspect** opens one reply beside the chat. Start with **Request** in
round 1 to see what OmniChat sent before the model took any action.
**Prompt** shows how the serving engine formatted that request when
available. **Response** shows what came back. **Turn** shows what
OmniChat kept, including the results of tools it ran.

```text
                            One user turn
                                  │
                 ┌────────────────┴─────────────────┐
                 │                                  │
          Saved chat record                  Live exchange
           SQLite · ChatTurn              OmniChat ↔ LLM Pool
                 │                                  │
                 │                      ┌───────────┼───────────┐
               Turn                  Request      Prompt     Response
                 │                      └───────────┼───────────┘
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

### One Inspector, four views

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
│  Er staat € 91.763,57 open.        │ Turn   [Request]   Prompt   Response     │
│                                    │                                          │
│        Welke categorie staat       │ chat.json access                         │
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

The sketch uses illustrative values. Show only Turn in phase 1. Add
Request and Response in phase 2, Files in phase 6 and Prompt in phase 7b.
Open Files without a selected reply or developer mode. Keep the
selected reply when switching tabs in the same chat.

| View | Source | What the user can inspect |
| --- | --- | --- |
| Turn | One [saved turn](chat-transcript.md#the-chatjson-format), fetched on demand | Question, attached names, model, time, answer, retained reasoning, calls, results, timings and outcome |
| Request | Selected fields from the actual outbound request | Instructions, ordered messages, tool definitions and model settings for this round |
| Prompt | Template output returned by the serving engine | The rendered text for this call, including any instructions and delimiters the template added |
| Response | Selected fields from the incoming stream | Returned text, reasoning when supplied, structured calls, finish reason, usage and timing for this round |

Offer Inspect once the reply ends, including after Stop or failure.
Open **Request · Round 1** for a captured text reply. Mark missing
rounds as gaps. If a reply stops before the first exchange arrives,
open **Turn** when the partial reply was saved. For a reopened chat or
a saved spoken turn, open **Turn** and mark the other views **Trace unavailable**.

Keep Inspect available when a reply has no answer text. Place it next
to the failure or activity row. If saving failed but a capture arrived,
keep Request and Response and mark Turn **Not saved**. If neither source
exists, explain that inspection is unavailable. Never borrow a nearby
turn's data.

**Turn** covers the whole turn. Group its contents by round. Show
incomplete calls, known outcomes, file changes and any gaps in retained
reasoning. Read the stored record even when the current history mode
is None. The [reasoning limit](chat-transcript.md#reasoning) applies
to the saved turn. A live response can contain more. Opening Turn from
Response 5 scrolls to round 5. Switching back keeps that round selected.

**Request**, **Prompt** and **Response** share a round selector. Preserve the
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
Response 1   Assistant returns reasoning_text and calls run_python as c1.
Turn         OmniChat executes c1 and records {"stdout":"1000\n"}.
Request 2    Assistant carries reasoning_content and c1, followed by its result.
Response 2   Assistant answers “Dat zijn 1.000 rijen.”
```

The result belongs to the tool execution. It first reaches the model
in Request 2. If the user stopped after the call, Turn can contain a
result that no subsequent request ever carried.

In Request, show `reasoning_content` under the assistant message that
carried it. Preserve it in raw views and exports. Turn stores retained
reasoning separately in `rounds[].reasoning`. A later turn's Full history
can include the call and result without this reasoning.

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

The [LLM Pool client](../app/upstreams/llm/client.py) uses the same
[field selection](../app/upstreams/llm/trace.py) for both profiles.
The [text route](../app/main.py) sends exchanges only on request.
The [browser](../static/src/workflows/chat/pool-trace.js) keeps them
in memory while the chat stays open.

Capture the final outbound fields after any system-message merge.
Read the response in the existing stream parser, before chat rendering
or filtering. Retain the selected fields in model order. The server
applies one explicit field list before sending anything to the browser.

| Source | Keep |
| --- | --- |
| Request | Model, instructions, ordered messages including assistant `reasoning_content`, offered tools, decoding settings, thinking or reasoning effort, streaming and parallel-call settings when present |
| Response | Unfiltered output text, reasoning text, structured calls, finish reason and the existing [round metrics](chat-transcript.md#the-chatjson-format) |
| Inspection metadata | Round number, history mode, transcript preference and availability, known message boundaries, completion state and safe error code |

Preserve the model-facing strings, including JSON strings in arguments
and tool results. Select fields inside structured events too. Exclude
transport headers, credentials, queue keys, raw error bodies, stack
traces, unrecognized event fields and internal diagnostics. A guest
error already sent as part of a tool result belongs to that result.
If a capture cannot be decoded, mark it incomplete. Never substitute
the original transport log.

**One response per round.** Use the text, reasoning and calls from
`response.completed` and the filtered metrics already collected for
the round. For a field with only streamed text, join its fragments in
order. Keep each field once. Discard the stream boundaries. If the
stream ends early, keep the prefix received and mark it partial.
Distinguish a prepared request, a response received and a failure before
any response.

A `trace.json` download contains an `exchanges` array in round order.
Keep annotations outside the model payload. This excerpt shows round 2
after tools closed. It omits `instructions`, which includes the clock
for this request.

```json
{
  "round": 2,
  "metadata": {
    "mode": "minimal",
    "state": "completed",
    "transcript_access": true,
    "transcript": {"state": "no_eligible_tools"}
  },
  "request": {
    "messages": [
      {"role": "user", "content": "Hoeveel rijen zijn 100 batches van 10?"},
      {
        "role": "assistant",
        "content": "",
        "reasoning_content": "Use Python.",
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
    "output_text": "Dat zijn 1.000 rijen.",
    "finish_reason": "stop"
  }
}
```

**Capture lifetime.** On desktop with `?dev`, capture each regular text
request even before the user opens the panel. Match it to the reply by
chat ID and request ID. When the server confirms the save, use the
returned turn ID to fetch Turn. Two identical questions in the same
chat must still open their own exchanges.

**Delivery.** When each model call ends, record the assistant message
and its tool calls on the turn before sending the exchange over the
reply stream. A Stop during delivery must leave the same calls on the
turn as a Stop with inspection off. Earlier rounds can survive a Stop
or disconnect. Mark gaps explicitly. Never reconstruct a missing
exchange from a saved turn or a status response.

Send the complete message list for round 1. For later rounds, omit
the preceding list only when it matches the start of the new list
exactly, after message merging and field selection. Send the number
of reused messages with the remainder. Always send the current round's
other fields in full. Instructions and tools can change independently.

For example, Request 2 above can reuse one user message. The browser
receives the assistant and tool messages and shows all three. Reuse
requires the immediately preceding round of the same request and a
matching message count. On a changed prefix, a skipped round or any
uncertainty, the server sends the whole list. If the browser lacks the
required base, mark a gap until it receives a complete list. Raw views,
copies and downloads use the expanded messages. The pool always receives
the full request.

**Memory limits.** Allow **2 MiB per exchange** on the server and
**16 MiB per open chat** in the browser. Count compact UTF-8 JSON
for each captured exchange with all messages expanded, even when the
browser shares a prefix. These limits cover the captured data. Rendering
and exporting a selection can use additional memory.

In a synthetic Full history with 200 earlier turns and one 4 KiB
tool result per turn, five new rounds took 5.7 MiB together. The
largest took 1.17 MiB. At 400 turns the first request alone exceeded
2 MiB. Release the server capture after each send and keep only the
message prefix needed for the next comparison.

Keep the selected trace while the panel is open. Evict other traces
oldest first. If an exchange still cannot fit, mark a gap. Never exceed
the budget, fail a reply or alter a model request for inspection.

Keep traces in memory only. Exclude them from SQLite, `chat.json`,
browser storage and logs. Render only the selected content. Clear the
selection and traces on chat change and discard late responses.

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

### Rendered prompt

On desktop with `?dev`, show **Rendered prompt · vLLM** as inert
monospace text. Preserve whitespace. Allow toggling line wrap and
copy the original string with **Copy prompt**. Keep role boundaries in
Request. User text can contain identical delimiters. Tokenization,
truncation and multimodal processing can change the eventual input.
Use the engine's token counts.

Keep the prompt once in `trace.json` as `exchanges[i].prompt_text`.
Mention sensitive content in **Privacy & data** and show **Includes
rendered prompts** before export when present. Keep Raw JSON and Copy
JSON scoped to their existing views. A missing prompt shows **Rendered
prompt unavailable for this round**. Never retry a call or reconstruct
the text. Prompts share the trace's lifetime, including on deletion.

Prioritize Request and Response within the existing limits. Measure the
expanded exchange first, then include the prompt only if the combined
JSON fits, including escaping and field overhead. In the browser, drop
older prompt strings before sacrificing ordinary exchanges. Clear any
affected view and refresh its export. Keep the existing gap and prefix
reuse rules for the base exchange.

**Cache observation.** On Glimmer 1.5, Low and Extra high rendered as
`Reasoning strength: 8.` and `Reasoning strength: 512.` With one tool
and fixed synthetic input, the prompts shared 2,358 leading bytes.
Low → Low → Extra high → Extra high → Low gave 0 → 2,560 → 0 → 2,560 →
2,560 cached tokens out of 2,670 each time. This result depends on the
template and cache state. It is not a release criterion.

### Two settings for a saved chat

Use the same five **History mode** choices and switch in both places.
See [automatic history compaction](automatic-history-compaction.md#what-auto-keeps).

| History mode | Example from the row-count turn |
| --- | --- |
| Auto (compaction) | Start in Full. Shorten large results first, then index older questions if needed. |
| Full | Keep `c1`, the program and `{"stdout":"1000\n"}`. |
| Placeholder | Keep `c1` and the program. Send the status and, when available, the result's address in `/chat.json`. |
| Minimal | Prefix the answer with `[Tools used: run_python (succeeded)]` and a blank line. |
| None | “Dat zijn 1.000 rijen.” |

**Allow access to chat.json** · Let the model look up earlier conversation
details that are missing from its context. Full keeps this preference for
later mode changes.

```text
Settings → New chats                   Recent chats → ⋯ → Chat settings
Browser defaults                       Saved with this chat
          │                                       │
          └── copied once at chat creation ───────►│
                                                  │
                                      Start of text or voice turn
                                                  │
                           ┌──────────────────────┴────────────────────┐
                     History mode                              chat.json access
                  Build earlier history                   Check each model round
```

**New chats.** Add a section beside Appearance on desktop and a New
chats page in the mobile settings sheet. Use “New chats only. Existing
chats keep their settings.” Store the pair per browser origin. Local
and public URLs have separate browser storage. Until the user saves
a preference, use the server's `tool_history_mode` and default Transcript
access to **On** on both profiles. The current deployment starts at
**None + On**.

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
2. Seed existing chats once with the server's `tool_history_mode` and
   **On**, even when access is blocked. Run the schema update outside
   normal startup. Preserve turns and files. Older turns keep their
   recorded mode and show **Unknown** for missing metadata.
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

When the server or profile blocks access, disable the switch, explain
why and preserve the preference. With `sandbox_chat_json` disabled, an
On preference shows **Unavailable · server**. When permission returns,
On takes effect and an explicit Off stays Off.

Turning access Off leaves ordinary uploads, generated files, saved
records and inspection available. Turning it back On also makes turns
recorded while Off eligible for later snapshots.

### Transcript availability in each round

Show the preference for the turn and the actual outcome for the selected
round. **On** can coexist with **Unavailable**. Evaluate these conditions
in order at the same point where the controller prepares the snapshot.

| First match | Inspector | Snapshot and model instructions |
| --- | --- | --- |
| Preference Off | Off | Skip serialization and the file instructions |
| Server or profile blocks access | Unavailable · server or profile | Skip serialization and the file instructions |
| No eligible history was shortened | On · Nothing omitted | Skip serialization and the file instructions |
| No offered tool can read chat files | Unavailable · no eligible tools | No snapshot or transcript notice |
| Formatted snapshot exceeds 8 MiB | Unavailable · over 8 MiB | No file or lookup instructions |
| Snapshot fits | Available · exact byte count | Existing availability notice and one read-only snapshot for eligible calls |

Use `off`, `server`, `profile`, `nothing_omitted`, `no_eligible_tools`, `too_large` and
`available` as recorded states. Missing data stays unknown. Store
`transcript_access` once on the turn and `transcript` on each round.
Include `bytes` only for `available`. Reuse the length of the prepared
bytes. Share the same facts with the live Inspector.

Full, failed turns and missing earlier reasoning alone never trigger
a snapshot. On Turn, show **Index before** when `placeholder_from` is
positive. Show **Full from** for every recorded `full_from`.
A context rejection and its retry have separate Request views, each
with its own history and availability.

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

Include the same `files` status on live completion, recovery and reopen.
For `changed`, add “This turn changed files.” For `unknown`, add “This
turn may have changed files.” Deletion cannot restore overwritten files.
If the chat also shows unsaved messages, warn that refreshing the saved
history will remove them from the screen.

Send the selected turn ID. Recheck owner, expiry and idle state on the
server. Serialize deletion with new turns and file changes. An active
reply, voice connection, pending playback or claimed send blocks it.
In one transaction, check that the expected ID is still the last
nonempty turn and set only its `record` to the empty BLOB `X''`. On a
conflict, refresh the selection and require a new confirmation.

Keeping the row prevents SQLite from reusing its ID and preserves the
unique chat and request ID pair. No message content remains in the row.
Skip empty records in history, inspection and exports. Keep counting
128 bytes per row against the storage quota. Deleting the chat removes
these rows too. Number visible turns by conversation order.

Check empty rows when claiming a request ID or [recovering a reply](chat-transcript.md#recovery-and-retries).
Reject a late POST with that ID before tools can run. Return `deleted`
without a turn on a status lookup. A reconnecting tab reports that the
turn was deleted elsewhere and file changes remain. It leaves the draft
alone. A deliberate repeat gets a new request ID.

After commit, remove the turn from live history before another reply
starts. Discard its inspection data and pending fetches. Redraw the
remaining turns without resetting the composer. Omit the deleted turn
from future requests and `/chat.json`. Copies already in files, downloads
or another tab can survive.

Return the question and `uploads` to the deleting tab. If the composer
has neither text nor pending files, restore both together. Mark the
attachments as already saved. On a deliberate send, submit their names
and recheck the current uploads. A replaced name refers to the current
file. Never resend or re-upload automatically. Leave an existing draft
and its attachments untouched.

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

Fetch names and sizes on open. Show **Loading files…** while waiting
and keep any earlier list for this chat visible. Show the empty state
for a saved chat only after a successful empty listing. A tool can
hold the chat lock while it queues and runs. The browser needs no lock
status or polling. Reading Turn and viewing a capture use no file lock.

Refresh on return, after uploads and after changed or uncertain tool
writes. Ignore late responses from another chat. Read metadata under
the existing chat lock without loading file contents. Recheck access
and open the current file at download time. If it disappeared, refresh
the list and explain why.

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
| Inspect a text exchange | `POST …/messages?dev` sends one selected exchange per model call. Ordinary sends carry no trace. |
| Inspect a saved turn | `GET …/turns/{turn_id}` returns one owned turn. Avoid sending all records when opening a chat or its settings. |
| Edit this chat | `GET …/settings` reads the pair for a sidebar entry. `PUT …/settings` validates and saves both values together. |
| Delete last turn | `DELETE …/turns/{turn_id}` requires the expected last turn in an idle chat. Return its question and upload names on success. |
| List files | `GET …/files` returns metadata for both trees. |
| Download a file | Add `GET …/input/{name}` beside the existing `GET …/output/{path}`. |

Validate the mode and a strict boolean. Return the existing not-found
response for missing, expired or unowned records. Refuse unavailable
file operations even when a caller constructs the URL manually. Keep
the [guest inactivity rules](persistent-chat-filesystem.md#retention-and-privacy).
Opening an Inspector or listing files must not keep an abandoned chat
alive.

### Comparing the ten combinations

Use one saved first turn with a known tool call and result. Keep the
model, thinking setting, instructions, prior turn and files fixed. Use
a controlled reply for automated checks. A live model can choose to
read a file, skip a tool or answer incorrectly.

| History mode | Access Off | Access On |
| --- | --- | --- |
| None | Conversation text | Same history + readable transcript |
| Minimal | Text with ordered outcomes | Same history + readable transcript |
| Placeholder | Calls, arguments and status placeholders | Add lookup addresses and a readable transcript |
| Full | Calls, arguments and original results | Same history without a transcript |
| Auto (compaction) | Full until results or earlier messages are omitted | Only add addresses and a transcript after an omission |

Assume eligible tools and a snapshot within the size limit. Compare
the first request of the follow-up turn. Account for the clock, labels
and file instructions. Verify the snapshot with a fixed sandbox call.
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
   pair for Minimal, Placeholder, Full and Auto. If a run changed files or the
   outcome is uncertain, restart the comparison in a new chat from
   step 1. Deleting the follow-up leaves `/output/` as it is.

The [earlier transcript experiments](chat-json-experiments.md) also
provide controls where the answer is already visible. Count unnecessary
lookups separately from correct answers.

### Outside this project

Leave the mobile Inspector, Temporary Chat controls, live voice capture,
whole-chat export, compaction, prompt tuning and model management for
separate work. Only phase 7 extends the LLM Pool API. Keep the Sandbox
Pool protocol and model tools unchanged.

## Implementation phases

Review this design before implementation. Each phase delivers a usable
change on both profiles. Check its box after approval and merge.

- [x] **1. Saved Turn** — inspect a stored reply on desktop, even after reopening.
- [x] **2. Desktop Request and Response** — follow a captured text reply by round.
- [x] **3. Chat settings** — choose both values for new and existing chats.
- [x] **4. Transcript status** — explain availability in each round.
- [x] **5. Delete last turn** — repeat a question against the same history.
- [x] **6. Files** — list and download current inputs and outputs.
- [x] **7a. LLM Pool** — return the rendered prompt on eligible requests.
- [x] **7b. Prompt** — inspect and export template output per round.

### 1. Saved Turn

Build the desktop panel around one owned record fetched on demand.
Render stored messages, calls, outcomes, reasoning and round metrics.
Use `ChatTurn.to_json(pretty=True)` for `turn.json`, raw viewing and
copying. Update Privacy & data. Offer Turn on both profiles with `?dev`.
Keep the existing inline trace local until phase 2 replaces it. Hide
Request and Response entirely in phase 1, including “Trace unavailable”.

Compare the download with the matching `turns[i]`. Reopen after restart.
Check saved voice turns, interrupted playback, shortened results,
reasoning gaps, errors, incomplete calls and replies without answer text.
Test stale fetches, another guest, a turn from another chat and expiry.
Ordinary history must still use the browser summary.

Check desktop and narrow screens with and without `?dev`. Test keyboard
navigation, long code, hostile markup, focus and independent scrolling.

### 2. Desktop Request and Response

Reuse the panel and renderers from phase 1. Add round navigation,
prompt and tool expansion, compact responses and `trace.json`. Apply
the same field selection on both profiles. Replace the inline viewer
and remove its `hasPoolTrace` branches, duplicate `diagnostic` on tool
events and reads of raw error bodies for tracing. Keep model-facing
tool results and HTTP 400 handling for context-limit errors.

Compare the expanded requests with a controlled pool. Test separate
and merged system messages, `reasoning_content`, repeated call IDs
across turns, parallel calls, HTTP errors, partial streams and missing
metrics. Verify that only desktop `?dev` requests ask for a trace.
Check changed prefixes, a missing round and a full list after a gap.
Verify a repeated completion appears once. Switch from Response 5
to Turn and back. Stop during exchange delivery and check the recorded
calls. Test disconnect, failed saves and reload.

Measure long chats before setting the byte budgets. Test eviction
while reading an older trace, changing chats and resizing. Check
that injected transport secrets and unknown fields stay out of both
the browser and downloads. The model payload must be identical with
inspection on and off.

### 3. Chat settings

Add the browser defaults, sidebar menu, per-chat persistence and the
shared controls. Apply the pair at the start of each text and voice
turn. The one-time schema update adds only the two settings columns
to `chats`. Test on a copy of the preceding schema. Preserve ownership,
turns, IDs, attempts and files. Document the deployment step in the PR.

Create A under None + On. Change the defaults to Minimal + Off and
create B. Change only A's mode to Full. After reload and a model switch,
expect A to use Full + On and B to use Minimal + Off. Create and
upgrade chats while access is blocked. Restore permission and verify
that On takes effect and explicit Off survives. Test Cancel, mobile
Back, two tabs and two utterances on one voice connection. Run the
ten combinations with a fixed result. Keep Temporary Chat unchanged.

### 4. Transcript status

Expose the one decision that already prepares the snapshot. Record
the turn preference, round state and byte count. Show these in Turn
and the live exchange. Preserve older records without inventing state.

Back up the private chat store and files with OmniChat stopped before
deploying. Phase 4 reads older turns without a migration. Once it saves
a turn, phase 3 cannot open that chat because its reader does not
recognize `transcript_access`. Roll forward with a corrected phase 4
build to keep those new turns accessible.

Test Off, server and profile denial, no eligible tools, exactly 8 MiB
and one byte over. Cross the limit in a later round. Check that Off
skips serialization, same-round calls see identical bytes and the
prompt matches availability. Keep System prompt expanded while moving
from three tools to zero. Verify that turning access back On can expose
a result recorded while Off.

### 5. Delete last turn

Back up the private store and files with OmniChat stopped. After the
first deletion, phase 4 cannot reopen that chat. Its reader expects
JSON in every turn row. Roll forward to retain newer turns and files.

Add conditional deletion and draft restoration. Reuse the message loop
from `replaceConversation` without its composer, upload or voice reset.
Check both file warnings on live and reopened replies.

Race deletion with another tab, an upload, playback and a late send.
Delete, replace, then try the stale delete again. Verify `deleted` on
reconnect, no automatic draft restoration in that tab and no duplicate
execution. Repeat a question with `report.pdf`. Check the upload notice
and confirm that no file bytes are sent again.

Delete down to zero, including a voice turn without a request ID.
Reopen and send again. Preserve drafts, files and settings. Check the
next request, source labels, Inspector and `/chat.json` for stale data.

### 6. Files

Add the folder button, current file list and input downloads. Reuse the
desktop panel and support the mobile file dialog. Complete the manual
comparison with the invoice fixture. Hold the lock during a listing
and verify the loading state and the previous list during refresh.

Test a full tree without reading file bodies for the listing, nested
outputs, empty replacements, missing files, duplicate names across
trees, unauthorized paths, expiry and disabled file access. Verify
that an upload called `chat.json` downloads its own bytes. Check Files
after deleting the last turn. Test narrow screens without `?dev` and
confirm that no mobile Inspector or live capture appears.

### 7a. LLM Pool

Accept an optional `return_prompt_text` flag on `/v1/responses`. Enable
it only for verified local vLLM streaming configurations on both sites.
Check the engine and template for support and private additions. Read
only the first chunk's nonempty string and send it in
`response.completed` as `metadata.prompt_text`. Ignore later nulls,
malformed or unsolicited fields and oversized prompts. Keep the shared
metadata filter, logging and remote requests unchanged.

Verify identical model payloads apart from the flag, with and without
tools. Test an unsupported build and Stop before completion.

### 7b. Prompt

Request the field only for eligible live captures. Add the Prompt view
and export to the existing Inspector. Verify two rounds with a tool
result, two thinking settings, a missing completion and an older pool.
Check Unicode, fake role markers, both byte limits, deletion and reopen.
Compare the two profiles. Keep saved turns and future requests unchanged.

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
estimates fixed once implementation starts. Discuss the diff as it
approaches an upper bound. Look for duplicate renderers, repeated state
or avoidable API fields. Keep access and recovery checks intact.

| Phase | Python Δ | JavaScript Δ | CSS Δ | HTML Δ | Total Δ |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1. Saved Turn | +20 to +40 | +110 to +180 | +72 to +126 | +12 to +25 | +214 to +371 |
| 2. Desktop Request and Response | +55 to +105 | +75 to +130 | +40 to +75 | +4 to +12 | +174 to +322 |
| 3. Chat settings | +50 to +85 | +95 to +160 | +45 to +85 | +26 to +48 | +216 to +378 |
| 4. Transcript status | +18 to +40 | +12 to +25 | +4 to +12 | 0 to +4 | +34 to +81 |
| 5. Delete last turn | +35 to +60 | +40 to +70 | +10 to +24 | +8 to +16 | +93 to +170 |
| 6. Files | +55 to +95 | +45 to +85 | +35 to +65 | +8 to +20 | +143 to +265 |
| **Phases 1–6** | **+233 to +425** | **+377 to +650** | **+206 to +387** | **+58 to +125** | **+874 to +1,587** |
| 7b. Prompt | +12 to +25 | +30 to +52 | +7 to +12 | +3 to +6 | +52 to +95 |
| **OmniChat total** | **+245 to +450** | **+407 to +702** | **+213 to +399** | **+61 to +131** | **+926 to +1,682** |

In phases 1–6 Python and JavaScript account for **+610 to +1,075**
lines. Before design review the estimate was +909 to +1,662 across all four
columns. The panel and shared rendering now fall in phase 1. Phase 2
reuses them and drops the stream event list. Keeping empty rows avoids
a table rebuild in phase 3 and a separate deletion marker in phase 5.
The estimate includes restoring saved attachments and showing file
warnings.

### Measured totals

Keep the baseline fixed. After each phase, enter the new totals with
net changes in parentheses. Link the code commits used for the count.

| Phase | Python LOC | JavaScript LOC | CSS LOC | HTML LOC | Total LOC | Commit hashes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 0. Baseline | 4,209 | 2,719 | 1,612 | 285 | 8,825 | [OmniChat `66017ad`](https://github.com/Bobcat/omni-chat/commit/66017ad5999ca95dc9b2bcd88b1637b7f31257ae) |
| 1. Saved Turn | 4,227 (+18) | 2,899 (+180) | 1,713 (+101) | 300 (+15) | 9,139 (+314) | [Saved Turn `8c7cad6`](https://github.com/Bobcat/omni-chat/commit/8c7cad62f4147b4e2a9ed6b0a7a07e36aa6584bd) · [Review fixes `ddcf20e`](https://github.com/Bobcat/omni-chat/commit/ddcf20e9ffeb76ea3b6101a13d406a4b85af9433) |
| 2. Desktop Request and Response | 4,295 (+68) | 3,018 (+119) | 1,726 (+13) | 312 (+12) | 9,351 (+212) | [Inspector `a1793a5`](https://github.com/Bobcat/omni-chat/commit/a1793a5118a141bdc5699e189e16f3db76da84e5) · [Review fixes `1d909ed`](https://github.com/Bobcat/omni-chat/commit/1d909ed664298a6ed37fabdb576f74262287743d) |
| 3. Chat settings | 4,344 (+49) | 3,144 (+126) | 1,805 (+79) | 355 (+43) | 9,648 (+297) | [Chat settings `3469b86`](https://github.com/Bobcat/omni-chat/commit/3469b866aae9c4ce0e525c16b50c4355077ab50b) · [Review fixes `f980d2f`](https://github.com/Bobcat/omni-chat/commit/f980d2f396cf4d14e30633caa862004c95c1d02b) |
| 4. Transcript status | 4,375 (+31) | 3,153 (+9) | 1,809 (+4) | 355 (0) | 9,692 (+44) | [Transcript status `846dc30`](https://github.com/Bobcat/omni-chat/commit/846dc30bbde41f2a8d0f4fdb1e3b1341bbce6408) |
| 5. Delete last turn | 4,416 (+41) | 3,244 (+91) | 1,822 (+13) | 370 (+15) | 9,852 (+160) | [Delete last turn `7d71f66`](https://github.com/Bobcat/omni-chat/commit/7d71f661f56ceedc6da2c5d2d7df48e4482d7058) · [Review fixes `c74eeb9`](https://github.com/Bobcat/omni-chat/commit/c74eeb9603fdfcf84c8ba1971d915747307573fb) |
| 6. Files | 4,459 (+43) | 3,371 (+127) | 1,873 (+51) | 390 (+20) | 10,093 (+241) | [Files `fd575b2`](https://github.com/Bobcat/omni-chat/commit/fd575b20052fdfb1f045945aaf414cd4b152ac47) · [Review fixes `b6402be`](https://github.com/Bobcat/omni-chat/commit/b6402bed7fd649c3902e9685aec15b4c85a8ccc6) |
| 7b. Prompt | 4,477 (+18) | 3,422 (+51) | 1,884 (+11) | 391 (+1) | 10,174 (+81) | [Prompt `5dc2485`](https://github.com/Bobcat/omni-chat/commit/5dc2485b03d58f1654f046ef451f1b0c5cd93cf7) · [Scrolling `5ff4879`](https://github.com/Bobcat/omni-chat/commit/5ff4879da97691736783dbbb0aa30b5a40ca25e6) · [Round switch `8109ad7`](https://github.com/Bobcat/omni-chat/commit/8109ad75e347027d229a792279df5665f8a22269) |

Count LLM Pool separately using the same Python rules. Record its
baseline just before phase 7a. Together 7a and 7b add an estimated
**77 to 140** production lines across both repositories.

| LLM Pool | Estimated Python Δ | Python LOC | Commit hashes |
| --- | ---: | ---: | --- |
| Baseline | | 11,021 | [LLM Pool `1500e7e`](https://github.com/Bobcat/llm-pool/commit/1500e7e3a8e1f68e7bfc1e271e3a0f2a8378c091) |
| 7a. Rendered prompt | +25 to +45 | 11,052 (+31) | [LLM Pool `101fe8d`](https://github.com/Bobcat/llm-pool/commit/101fe8d057264a61fafe2de9b38f7e084d27aa33) |
