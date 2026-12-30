# Finding your way around the OmniChat backend

Under `app/`, open `agent/tool_loop.py` to follow a reply, `voice/` for
speech and playback, and `chats/` for turn records, storage and files.
The routers in `api/` handle 24 HTTP operations and the voice WebSocket.
They share access checks in `api/access.py`. Open `main.py` for service
startup, router registration, the home page and static assets.

This refactor keeps the browser API, model requests, saved data and
access rules unchanged. It covers the OmniChat backend only. Skills,
new prompts, database changes and changes to the pools are out of scope.

## Design

### Target layout

```text
app/
├── main.py                  FastAPI app, lifespan, home page, assets and errors
├── config.py                Settings and limits
├── api/
│   ├── access.py            Origins, profiles, guest cookies and ownership
│   ├── chats.py             Saved chats, settings, turn records and deletion
│   ├── files.py             File routes and shared transfer code
│   ├── models.py            Catalogue, defaults, reply controls and ModelSwitch
│   ├── replies.py           Start, stream, stop and recover a reply
│   ├── temporary.py         Temporary Chat routes and session credentials
│   └── voice.py             Voice cookie and WebSocket endpoint
├── voice/
│   ├── session.py           Speech recognition, replies and playback
│   └── turn_taking.py       Silence and interruptions
├── agent/
│   ├── tool_loop.py         Conversation, model rounds, tools and Stop
│   ├── tool_batch.py        Validate calls, run a batch and collect results in order
│   ├── prompts.py           Instructions, tool descriptions and text templates
│   ├── temporary.py         In-memory sessions, accounting and expiry
│   ├── history/
│   │   ├── compaction.py    Decide how much history fits
│   │   ├── selection.py     Ask the resident model which exchanges to keep
│   │   ├── render.py        Build messages from earlier turns
│   │   └── tokens.py        Estimate the size of text and messages
│   └── tools/
│       ├── available.py     Assemble the handlers for a reply
│       ├── contract.py      ReplyTool, prepared calls, results and errors
│       ├── bash.py          Run a program through Sandbox Pool
│       └── web_search.py    Prepare searches and number sources
├── chats/
│   ├── turns.py             ChatTurn, chat.json, reasoning and browser records
│   ├── store.py             SQLite, ownership, expiry and recovery
│   └── files.py             Saved and in-memory files, locks, quotas and publication
└── upstreams/               Pool clients and protocol details
    ├── llm/
    ├── sandbox/
    ├── asr/
    └── tts/
```

### Follow a reply

```text
api/replies.py ──────────────────────────┐
api/temporary.py → agent/temporary.py ───┼─→ agent/tool_loop.py
api/voice.py     → voice/session.py ─────┘   Conversation.reply()
```

All three paths use the same loop. A saved chat and its voice session
share a live conversation. Temporary Chat owns a separate conversation
and keeps its turns and files in memory. For voice, playback confirmation
determines which spoken text becomes part of the chat.

| To find out… | Start here | Then follow |
| --- | --- | --- |
| What the model sees after a cut | `agent/history/render.py` | `compaction.py` for the cut and `selection.py` for retained positions |
| What the model sees during a tool loop | `agent/tool_loop.py` | `agent/prompts.py` for the wording |
| Why a guest can use Bash | `api/access.py` | `api/replies.py` passes the permitted resources to `agent/tools/available.py` |
| How to add a tool | `agent/tools/contract.py` | Implement the handler and register it in `available.py` |
| What survives Stop | `agent/tool_loop.py` keeps partial text and `agent/tool_batch.py` collects finished calls | `api/replies.py` records the attempt via `chats/store.py`. Temporary Chat uses `agent/temporary.py`. Voice uses playback progress from `voice/session.py`. |
| How the app detects the end of speech | `voice/turn_taking.py` | `voice/session.py` starts the reply |
| Which model can be unloaded | `api/models.py` | `upstreams/llm/client.py` sends the pool request |
| Where an uploaded file goes | `api/files.py` | `chats/files.py` owns the chat's file tree |

### One turn, several uses

Keep the recorded messages, browser view and JSON encoding together in
`chats/turns.py`. Move `ChatTurn.history()`, `Conversation._model_history()`,
the omission notice and the rendering of selected exchanges to
`agent/history/render.py`. A history mode changes only the next request.
Reopening a chat or switching models must leave the original turn intact.

Keep one exchange renderer for `fit_selection()` and `selected_history()`.
The former budgets for file pointers even when the file may be unavailable.
The latter includes them only when the file is available. Both use
`prose_tokens()` to check that shortening saves space. Move the four
estimates to `tokens.py` so rendering never imports compaction.

```text
selection → compaction → render → tokens
```

### The API boundary

Keep `app.main:app` as the entry point. Register each FastAPI
`APIRouter` in `main.py`. Share services through the existing app state.
Keep the store lock, guest cleanup, static asset policy and exception
handler there. The handler identifies several file and turn endpoints
by function identity to set `Cache-Control: no-store` on errors.

- `access.py` owns shared checks, including `temporary_public_request()`.
  This lets the model list check Temporary Chat eligibility without
  importing its routes. Each endpoint still checks access at the same
  points, including after awaits where ownership can change.
- `models.py` owns listing, loading, per-chat selection, reply controls
  and the existing `ModelSwitch` class.
  OmniChat decides which idle model to unload and when to restore it.
  The pool client handles the protocol. Keep model loading local and
  exclude remote models from public and temporary chats.
- `replies.py` keeps `send_message()` and `reply_status()` with
  `ChatMessage`, `live_chat()`, `reply_tools()` and `ReplyResponse`.
  Define `INSTANCE_ID` here once for both the home page and reply
  recovery. A disconnect must cancel the stream even while a tool waits.
- `temporary.py` keeps its own request limits and credential checks.
  Reuse upload and download helpers from `api/files.py`. Preserve the
  distinction between a session in memory and a saved chat on disk.

### Import rules

Arrows show allowed imports. A module can skip layers to its right.
For example, the voice session uses the ASR and TTS clients directly.

```text
main → api → voice → agent → chats → upstreams
```

Enforce these boundaries in [the architecture tests](../tests/test_architecture.py).
Keep the check for unknown packages and the ban on importing `sandbox_pool`.

- No application module imports `main`. All may use `config`. Neither
  `config` nor `agent/prompts.py` imports application code.
- Within `api/`, shared access checks never import routes. The model
  routes never import the temporary routes.
- Within `agent/`, `temporary.py` may import `tool_loop.py`, which may
  import `tool_batch.py`. Forbid the reverse imports. Both the loop
  and the batch can import only `contract.py` from `tools/`.
  Keep history and tools independent of each other, the loop and
  temporary sessions. Tools may import only `files.py` from `chats/`.
- `chats/store.py` can use turns and files. Neither imports the store.
  Pool clients import only other upstream modules and configuration
  from the application.

### Keep the decisions in the tool loop

The original [reply()](https://github.com/Bobcat/omni-chat/blob/05d30cb5dc7955eb51ddd3a38195c7c11dce72d4/app/conversation/controller.py#L111-L522)
spanned 412 lines, including a 276-line loop. The loop now takes 59
lines. `_ReplyContext` reuses the history prefix. `_stream_round()` reads
one model stream and `run_batch()` executes its tool calls. The following
decisions stay together in `reply()`.

1. Prepare the round and stream model events. On a context rejection,
   retry that round once in Auto only if no output or reasoning has
   started and compaction changes the bounds. Keep the rejected round
   in the trace when tracing is enabled.
2. Decide whether to finish, run tools or ask once more for a final
   answer after tools close. A final answer retry is separate from
   a context retry.
3. Run a batch concurrently. Record results in call order. Add the
   assistant message and matching results to the active loop. Preserve
   the model's reasoning replay policy and each tool's remaining budget.
4. On Stop, close nested streams, collect already finished calls,
   cancel and await remaining tasks, then propagate cancellation.
   Keep published files and the existing save and recovery rules.

Aim for a loop that fits on one screen. Avoid passing a long list of
mutable values between helpers or adding classes just to meet a line
count. Review the flow beside the original, including every early exit.

## Implementation and review

Review this design first. Use a fresh branch from `main` and one PR per
phase. Stop after each for review. Run the Python suite with isolated
fixtures. Update test imports, patch targets, logger names and tracked
evals in the phase that moves each symbol. Check offline that every
`app` import under `tests/` resolves, including scripts the suite never
loads. Remove obsolete paths without re-exports.
Keep the [working agreements](../AGENTS.md) current. Leave earlier
design documents as historical records.

- [x] **1. Separate history rendering.** Extract `render.py` and
  `tokens.py` under `conversation/` first. Move `reply_instructions()`
  into the controller and retire `instructions.py`. Check all five
  modes, interrupted and failed turns, selected excerpts and file
  pointers. Compare the messages, estimates and stored JSON before
  and after. This removes the import from turns to prompts before
  the package move.
- [x] **2. Move the modules.** Change the architecture tests and move
  files with `git mv` in the same PR. Move `live_voice.py` to
  `voice/session.py` and `realtime_turn_engine.py` to `voice/turn_taking.py`. Rename
  `controller.py` to `tool_loop.py`, `model.py` to `turns.py` and
  `tool_selection.py` to `available.py`. Move `model_switch.py` to
  `api/models.py`. Routes stay in `main.py` until phase 3. Add a short
  purpose line where missing. Check both allowed and forbidden imports.
- [x] **3. Split the routes.** Start with access checks and shared
  reply code. Add the routes to their target modules.
  - Compare `app.openapi()` before and after for the 24 HTTP routes
    under `/api/`. Check the voice WebSocket, home page and assets separately.
  - Compare the AST of each moved function and class with the original.
    Allow only the decorator change from `@app` to `@router`. This one-off
    check catches lost ownership and session checks after an await.
  - Read `data-instance` from the home page in the recovery test. Check
    recovery across a restart, local and public access, temporary credentials,
    cookie renewal, model switching, file transfers and error headers.
- [x] **4. Shorten the tool loop.** Compare event order, pool requests
  and saved turns using identical scripted streams. Cover both retries,
  tool refusal, duplicate IDs, Stop while queued or running, a later
  call finishing first, memory limits and interrupted playback. Check
  that a disconnect releases the sandbox slot and the chat lock.
  Apply the same restriction on tool imports to `tool_batch.py`.
- [ ] **5. Clean up the local checkout.** After merging phase 4, check
  `app/` for cached Python bytecode whose source file no longer exists.
  Remove only ignored, stale `.pyc` files and the directories they leave
  empty, including `attachments/`, `conversation/` and `tools/`.
  Verify that tracked files are unchanged. This local step needs no PR
  and adds no source lines.

For each PR, ask the reviewer to follow a reply using the lookup table.
Record regressions separately from architecture suggestions and possible
LOC savings. After approval, tick the phase, enter the measured row and
update the file counts. Verify them against the merge.

## Lines of code by phase

### Estimated net changes

Use the [existing Python counting rules](chat-inspector.md#lines-of-code-by-phase).
Count tracked `app/**/*.py` excluding generated `tts_pb2.py`, blanks
and comment-only lines. Tests, docs and configuration do not count.
Keep the estimates for comparison. Splitting routes duplicates imports.
The main question is how much code a reader needs to follow in each file.

| Phase | Python Δ | Main source of change |
| --- | ---: | --- |
| 1. History rendering | −10 to +20 | Shared renderer and token estimates |
| 2. Module moves | +10 to +30 | Imports and module descriptions |
| 3. API routes | +90 to +130 | Routers and imports |
| 4. Tool loop | −30 to +60 | Extracted functions and cleanup |
| **Total** | **+60 to +240** | |

### Production LOC per file

Paths are relative to `app/`. Follow a renamed file across the same row.
In phase 1, `render.py` and `tokens.py` start in `conversation/`. A dash
means the file does not exist. Leave future phases blank. Omit empty
package markers.

| Original file | Target file | Baseline | 1 | 2 | 3 | 4 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `main.py` | same | 1,019 | 1,019 | 1,020 | 201 | 201 |
| `config.py` | same | 124 | 124 | 125 | 125 | 125 |
| — | `api/access.py` | — | — | — | 79 | 79 |
| — | `api/chats.py` | — | — | — | 116 | 116 |
| — | `api/files.py` | — | — | — | 124 | 124 |
| `conversation/model_switch.py` | `api/models.py` | 81 | 81 | 82 | 199 | 199 |
| — | `api/replies.py` | — | — | — | 199 | 199 |
| — | `api/temporary.py` | — | — | — | 210 | 210 |
| — | `api/voice.py` | — | — | — | 89 | 89 |
| `conversation/live_voice.py` | `voice/session.py` | 398 | 398 | 399 | 399 | 399 |
| `conversation/realtime_turn_engine.py` | `voice/turn_taking.py` | 30 | 30 | 31 | 31 | 31 |
| `conversation/controller.py` | `agent/tool_loop.py` | 501 | 509 | 509 | 509 | 418 |
| — | `agent/tool_batch.py` | — | — | — | — | 146 |
| `conversation/instructions.py` | — | 11 | — | — | — | — |
| `prompts.py` | `agent/prompts.py` | 101 | 101 | 101 | 101 | 101 |
| `conversation/temporary.py` | `agent/temporary.py` | 166 | 166 | 166 | 166 | 166 |
| `conversation/compaction.py` | `agent/history/compaction.py` | 185 | 153 | 153 | 153 | 153 |
| `conversation/selection.py` | `agent/history/selection.py` | 72 | 73 | 73 | 73 | 73 |
| — | `agent/history/render.py` | — | 69 | 69 | 69 | 69 |
| — | `agent/history/tokens.py` | — | 12 | 12 | 12 | 12 |
| `conversation/tool_selection.py` | `agent/tools/available.py` | 16 | 16 | 17 | 17 | 17 |
| `tools/contract.py` | `agent/tools/contract.py` | 47 | 47 | 48 | 48 | 48 |
| `tools/bash.py` | `agent/tools/bash.py` | 129 | 129 | 130 | 130 | 130 |
| `tools/web_search.py` | `agent/tools/web_search.py` | 161 | 161 | 162 | 162 | 162 |
| `conversation/model.py` | `chats/turns.py` | 200 | 164 | 164 | 164 | 164 |
| `conversation/store.py` | `chats/store.py` | 287 | 287 | 288 | 288 | 288 |
| `files.py` | `chats/files.py` | 420 | 420 | 420 | 420 | 420 |
| `upstreams/llm/client.py` | same | 320 | 320 | 321 | 321 | 321 |
| `upstreams/llm/tool_text.py` | same | 54 | 54 | 55 | 55 | 55 |
| `upstreams/llm/trace.py` | same | 91 | 91 | 92 | 92 | 92 |
| `upstreams/sandbox/client.py` | same | 171 | 171 | 171 | 171 | 171 |
| `upstreams/sandbox/files.py` | same | 75 | 75 | 75 | 75 | 75 |
| `upstreams/sandbox/ipc.py` | same | 60 | 60 | 60 | 60 | 60 |
| `upstreams/asr/pool.py` | same | 83 | 83 | 84 | 84 | 84 |
| `upstreams/tts/client.py` | same | 41 | 41 | 42 | 42 | 42 |
| **Total** | | **4,843** | **4,854** | **4,869** | **4,984** | **5,039** |

### Measured totals

Report Python LOC and the delta from the previous phase. Separate
unrelated changes. For readability, count **physical lines** in the
largest file and function and in the main round loop, including blanks
and comments. Use the same tracked files. For functions and the loop,
count from `def`, `async def` or `while` through the final statement
using Python's `ast` line numbers. Exclude decorators.

| Phase | Python LOC (Δ) | Largest file | Largest function | `reply()` | Round loop | Commit hashes |
| --- | ---: | --- | --- | ---: | ---: | --- |
| Baseline · 30 Dec 2026 | 4,843 | `main.py` 1,192 | `Conversation.reply` 412 | 412 | 276 | [`05d30cb`](https://github.com/Bobcat/omni-chat/commit/05d30cb5dc7955eb51ddd3a38195c7c11dce72d4) |
| 1. History rendering | 4,854 (+11) | `main.py` 1,192 | `Conversation.reply` 412 | 412 | 276 | [`9fd3370`](https://github.com/Bobcat/omni-chat/commit/9fd337047fa0911d55dac9f7893ad1db99e4d8e0) |
| 2. Module moves | 4,869 (+15) | `main.py` 1,194 | `Conversation.reply` 412 | 412 | 276 | [`dad4a05`](https://github.com/Bobcat/omni-chat/commit/dad4a0575776666de0d881c3c6aa25c5b07455df) |
| 3. API routes | 4,984 (+115) | `agent/tool_loop.py` 550 | `Conversation.reply` 412 | 412 | 276 | [`ff86686`](https://github.com/Bobcat/omni-chat/commit/ff86686a76edf4c61e74840760b26d305b459741) |
| 4. Tool loop | 5,039 (+55) | `chats/files.py` 500 | `Conversation.reply` 174 | 174 | 59 | [`9e0e997`](https://github.com/Bobcat/omni-chat/commit/9e0e99784191541f04f40999b183f01b55ba3672) |
