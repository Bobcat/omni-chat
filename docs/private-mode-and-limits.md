# Private chat and storage limits in OmniChat

Proposal for review. The [current limits](#current-limits) are the baseline.
Test the proposed budgets under load before adopting them.

A guest who generates ten files in a chat can download all ten, repeatedly,
while the chat and its files are available. Generating the next file never
silently replaces an earlier one. This applies to regular and private chats.

## What private means

Start a new, empty chat. Bind its mode to the session on the server. An existing
chat keeps its history and retention policy. A private chat has no saved title,
sidebar entry, search index, recovery record or export on the host.

OmniChat processes the conversation during the session. It must leave no
readable chat content, uploads or generated files on the host after the
session ends. Technical records can still show that someone used the service.
The host can see content during processing. Downloads the guest saves on
their device remain there.

**Web search stays available automatically.** The local model can send a short
query with language and date filters to DeepSeek Search. The query can reveal
details from the conversation. Ask the model to omit personal details and
file excerpts. This instruction cannot guarantee redaction. Send only the
[search request](../app/tools/web_search.py), never the conversation or a file
as an extra payload. Disclose the external processing and make no promise
about the provider's retention. Keep search terms, sources and results out
of persistent local storage.

## Data handling

| Data | Regular chat | Private chat proposal |
| --- | --- | --- |
| Messages, replies and tool activity | Saved in SQLite | Session memory only, including partial replies and tool results |
| Uploads and filenames | File storage and database records | Bounded memory only |
| Generated files | Stored under a file ID and linked to the turn | Keep small CSVs in memory. Allow encrypted temporary storage for larger outputs under the conditions below |
| Model and diagnostics | Existing model and local diagnostic controls | Local inference only. Reject remote chat models and suppress developer traces on the server, including on error |
| Live voice and MP3 | Existing separate speech workflows when enabled | Unavailable until each service can enforce private retention |
| Browser | Can reopen saved chats while authorized | Keep session data in the tab's memory. Use no-store responses. Do not write content to browser history, persistent storage or offline caches |

Keep the existing origin, owner, chat and file checks on every request.
A chat ID or a download URL alone grants no access. Keep the guest as the
sandbox queue key. Private mode grants no additional tools or public upload access.
Run inspection and code only in the existing sandbox. Enable private files
only when input, generated code, scratch space and results meet the same
retention rules. Reject an unsupported operation before accepting its bytes.

### Session lifetime

- End immediately on explicit close. A server restart invalidates all private
  sessions. Tab closure requests termination. If that signal is lost, the
  idle timeout applies. Reloading the page cannot recover a private chat.
- Expire after **30 minutes of inactivity**. Count accepted user actions such
  as a message or download. Polling, retries and keepalives cannot extend it.
  Check expiry on access and sweep at least once a minute without traffic.
- A lost stream or Stop cancels the reply. It does not end the session or
  remove earlier files. Never reconcile a private reply through saved history.
- On end, revoke access first. Cancel work and transfers, reject late results,
  release buffers and destroy any session key. Retry failed file removal.
  Sweep abandoned encrypted files at startup. Never resume a private session.

### Temporary output on disk

Larger outputs can contain the entire source document. Encrypt them before
the first disk write with authenticated encryption and a fresh per-session
key. Bind each file to its session and opaque file ID. Keep keys, filenames
and the download catalog in memory. Exclude the directory from backups,
snapshots and public file serving.
Authenticate each download and verify integrity before releasing plaintext.

Check proxy buffering, temporary files, swap, crash dumps, model caches and
service logs across the whole path. Keep prompts, replies, filenames, search
terms, credentials and file bytes out of logs, including errors. Use aggregate
metrics where possible. Document any remaining access metadata and its lifetime.
If protections cannot be verified, keep that path disabled. Never spill plaintext
to disk or switch a private request to regular storage.

## Current limits

| Resource | Enforced today |
| --- | --- |
| [Text and attachments](../app/main.py) | 16,000 characters per message and at most one explicit CSV file ID per message |
| [CSV upload](../app/upstreams/sandbox/client.py) | 1 MiB per file |
| [Generated CSV](../app/tools/create_csv.py) | 4 KiB, at most 128 rows and 128 columns, one published file per reply |
| [CSV capacity](../app/attachments/service.py) | 10 per guest across all chats, 128 per instance. Uploads and outputs share both limits. One CSV write at a time per instance |
| [MP3](../app/upstreams/sandbox/client.py) | 128 MiB and two hours per file. Separate from CSV accounting |
| [Web search](../app/conversation/tool_selection.py) | Up to four calls per reply, eight seconds per search. The model supplies up to 96 query characters before filters |

[CSV expiry](../app/conversation/store.py) follows guest expiry or 30 days
without a chat update. An hourly sweep skips busy chats. Removing an idle
conversation from memory after 24 hours does not delete SQLite history.
The 365-day guest lifetime limits access. It does not schedule deletion
of stored chats or audio. The [upload client](../static/src/api-client.js)
currently puts CSV and MP3 names in the query string, visible to access logs.
Remove them from URLs for both modes before introducing private uploads.

## Proposed limits for both modes

One upload currently leaves room for at most nine generated CSVs, even
with no other files. Separate input and output allowances. Keep the existing
per-format, message, tool and model context limits. Count reservations alongside completed files.

| Resource | Regular | Private |
| --- | --- | --- |
| CSV uploads | 10 per guest | Same shared guest allowance |
| Generated results | 20 per chat, 40 per guest | Same shared allowances |
| CSV files across all guests | 128 per instance | Same shared pool |
| CSV retention | Keep the current expiry policy | End of session at the latest |
| Session capacity | Saved chats keep their existing lifecycle | 2 simultaneous private sessions per guest, 16 per instance |
| Private conversation content | Existing model context limit applies | 4 MiB of UTF-8 session content per chat, also subject to the model context limit |
| MP3 | Keep the per-file limits. Propose 2 stored uploads per guest and 8 per instance | Disabled pending speech-service verification |

All guest and instance file limits span both modes and all tabs. The first
applicable limit wins. Ten current CSV outputs total at most **40 KiB**.
At the proposed limits, 128 CSVs use at most 128 MiB of file content and
16 private conversations use up to 64 MiB of text. These figures exclude
working copies, model memory, Python objects and sandbox overhead.

For future larger generated files, evaluate **50 MB per file and 250 MB per
chat**, with 500 MB per guest and 2 GB per instance across both modes.
These are decimal byte budgets for outputs. They do not raise the CSV limit
or authorize another file type. Measure peak usage and reserve disk space
for encryption overhead and cleanup before enabling larger files.

### When a limit is reached

Reserve capacity before upload or generation. Enforce byte limits while
streaming, including when the client omits the length. Release reservations
on failure, cancellation or disconnect. Keep pending deletions charged to
physical capacity until removal succeeds. Do not evict existing downloads,
truncate results or report a file as ready before publication succeeds.

Reject the new operation with the limiting scope and the applicable limit.
Keep existing files downloadable and let the guest continue unrelated work.
A saved chat over a new limit remains readable. Switching modes or opening
another tab cannot reset a guest's budget. A new guest cookie cannot reset
the instance limits. For private text, count messages, replies and tool data
as they arrive. Stop the turn at the byte limit and keep prior downloads
available until the session ends.

## Delivery and verification

1. **Text and search.** Verify that a private chat never enters the
   [saved chat store](../app/conversation/store.py). Test Stop, reconnect,
   tab loss, expiry without traffic and restart. Inspect a fake search
   provider's requests and confirm remote chat and local debug flags fail closed.
2. **Files.** With capacity available, upload one CSV and generate ten results
   in each mode. Download all ten twice and compare their contents. Force a
   failure on the next write and confirm the ten files still work. Test the
   20th and 21st results, duplicate names, concurrent final-slot requests,
   wrong owners, mixed modes, expiry during a transfer and interrupted writes.
   Verify the regular chat still reopens and private links stop working.
3. **Speech.** Trace microphone chunks through [ASR Pool](../app/upstreams/asr/pool.py)
   and uploaded MP3s through the [worker queue](../app/upstreams/asr/worker.py).
   Include transcripts, derived audio and TTS. Test rejection before admission,
   timeout, cancellation, crash, restart and idle cleanup in every service.

Use unique synthetic markers in an isolated test deployment. Check databases
and journals, staging areas, service work directories, logs and browser storage.
Verify encrypted remnants cannot be opened after key loss. Record gaps before
making any retention claim. UI design, changes to existing history and service
deployment are outside this proposal.
