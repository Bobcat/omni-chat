# Temporary Chat and storage limits in OmniChat

Proposal for review. The [current limits](#current-limits) are the baseline.
Test the proposed budgets under load before adopting them.

On the direct local listener, a guest who generates ten files can download
all ten repeatedly. Regular chats keep them until deletion or expiry. In
Temporary Chat, downloads work only while the original tab keeps the chat
open. Reloading or closing the tab ends access. Generating another file
never silently replaces an earlier one.

## What Temporary Chat means

Use **Temporary Chat** as the feature name. It describes how long OmniChat
keeps the conversation. Technical records and external services have their
own retention policies.

**Proposed wording for guests**

> **Temporary Chat**
>
> This chat won't appear in your history. OmniChat automatically deletes
> your messages, uploads and generated files after the session ends.
> Search queries may reveal details from this chat to DeepSeek Search.
>
> **Learn more**

Explain in **Learn more** that closing or reloading the tab ends access
immediately. If the server misses the close signal, the session expires
after 30 minutes of inactivity. Describe the technical records that remain,
how long they last and which providers can see data. Explain that downloaded
copies stay on the guest's device and encrypted files may remain on the host
until cleanup succeeds. OmniChat destroys the decryption key at session end.

Each temporary chat has one **session** that holds its state in memory.
The guest cookie identifies its owner across tabs. A voice connection uses
the same session. Start each temporary chat empty and fix its mode on the
server. Existing chats keep their history and retention policy. Temporary
chats have no saved title, sidebar entry, search index or recovery record.

OmniChat processes the conversation during the session. It must leave no
readable chat content, uploads or generated files on the host after the
session ends. Technical records can still show that someone used the service.
The host can see content during processing. Saved downloads remain on the
guest's device. The browser may also retain download names, URLs and drafts
in its own history or session restore data.

**Public access.** Reject temporary chats on the public origin until the
operator identifies every TLS termination point and tests that on-host
proxies and tunnel clients keep requests and replies out of persistent
buffers, logs and caches. If a provider terminates TLS off the host, name
it before the guest starts a temporary chat. Explain that it can read the
entire conversation and that OmniChat cannot guarantee its retention policy.
Reject routes with unknown providers or missing disclosures. Files and code
remain local only.

**Web search stays available automatically.** The local model can send a short
query with language and date filters to DeepSeek Search. The query can reveal
details from the conversation. Ask the model to omit personal details and
file excerpts. This instruction cannot guarantee redaction. Send only the
[search request](../app/tools/web_search.py), never the conversation or a file
as an extra payload. Disclose the external processing and make no promise
about the provider's retention. Keep search terms, sources and results out
of persistent local storage.

## Data handling

| Data | Regular chat | Temporary Chat proposal |
| --- | --- | --- |
| Messages, replies and tool activity | Saved in SQLite | Session memory only, including partial replies and tool results |
| Uploads and filenames | File storage and database records | Bounded memory only |
| Generated files | Stored under a file ID and linked to the turn | Keep small CSVs in memory. Allow encrypted temporary storage for larger outputs under the conditions below |
| Model and diagnostics | Existing model and local diagnostic controls | Local inference only. Reject remote chat models and suppress developer traces on the server, including on error |
| Live voice and MP3 | Existing separate speech workflows when enabled | Unavailable until each service can enforce the retention rules for Temporary Chat |
| Browser | Can reopen saved chats while authorized | OmniChat keeps content in tab memory, sends no-store responses and writes no content to URLs, browser storage or offline caches |

Keep the existing origin, owner, chat and file checks on every request.
In Temporary Chat, reading or writing content, including downloads, also
requires a credential held in the original tab's memory. Keep it out of
URLs and logs.
A chat ID alone grants no access. Keep the guest as the sandbox queue key.

**Code and files in Temporary Chat require Sandbox Pool.** A program can
contain pasted text or entire CSV rows, even without an upload. Disable
`run_python`, Bash, `create_csv`, uploads and inspection in temporary chats
until the sandbox keeps programs, input, scratch data and results off
persistent storage and passes the tests below. Enforce this at tool selection
and dispatch. Reject unsupported uploads before accepting bytes. Never run
tools outside the sandbox.

Temporary Chat and each sandbox capability in this mode default to off.
Operators enable them explicitly after verification. For every sandbox
job, the [client](../app/upstreams/sandbox/client.py) sends a metadata
header and waits for the authenticated pool to confirm `volatile-v1` for
that job on the same connection. Only then does it send program and file
bytes. Missing or incompatible declarations stop the transfer, including
after rollback. Upgrade both sides together. Regular chats use the same
protocol and keep their usual history and file storage. The declaration
alone does not establish that the deployment passes the tests below.

### Session lifetime in Temporary Chat

- Ending the chat, starting another chat or opening a saved chat in the same
  tab ends the session. Warn before replacing it and allow the guest
  to cancel. Switching tabs or downloading a file leaves it open.
- Reload and tab closure end browser access immediately. Request server
  cleanup on departure. If the signal is lost, the idle timeout still applies.
  A server restart invalidates every Temporary Chat session.
- Expire after **30 minutes of inactivity**. Count accepted user actions such
  as a message or download. Polling, retries and keepalives cannot extend it.
  Check expiry on access and sweep at least once a minute without traffic.
- At the two-session limit, offer the guest all their temporary chats with no
  work or transfer in progress. Show only start and last activity times.
  Warn that downloads will be lost. Replace only the chat the guest selects
  and confirms. Recheck ownership, last activity, pending work, transfers
  and capacity atomically. If the choice is stale or no chat is eligible,
  decline the new start. Never evict another guest's chat.
- On end, revoke access first. Cancel work and transfers, reject late results,
  release buffers and destroy any session key. Retry failed file removal.
  Sweep abandoned encrypted files at startup. Never resume a temporary chat.
- If a download returns 404, check the session. A 404 for the session
  itself ends the chat in that tab. Clear its content, credentials and links,
  explain that it ended and offer only to start a new chat. Never resend
  into a regular chat.

### Interrupted replies

Stop or a lost stream cancels the reply and preserves earlier downloads.
After the turn settles, use its request ID to read the outcome from the
session's memory. Show the accepted turn, including any interrupted answer,
exactly once. Restore the draft only on confirmed absence. If the outcome
is unknown, mark it unconfirmed and retry the lookup before continuing.
Never resend automatically or consult saved history. Expiry ends recovery.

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
Keep a path disabled if any required protection is unverified or a disclosure
is missing. Never spill plaintext to disk or switch to regular storage.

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
Remove them from URLs for both modes before enabling uploads in Temporary Chat.

## Proposed limits for both modes

One upload currently leaves room for at most nine generated CSVs, even
with no other files. Separate input and output allowances. Keep the existing
per-format, message, tool and model context limits. Count reservations
alongside completed files.

| Resource | Regular chat | Temporary Chat |
| --- | --- | --- |
| CSV uploads | 10 per guest | Same shared guest allowance |
| Generated results | 20 per chat, 40 per guest | Same shared allowances |
| CSV files across all guests | 128 per instance | Same shared pool |
| CSV retention | Keep the current expiry policy | End of session at the latest |
| Session capacity | Saved chats keep their existing lifecycle | 2 simultaneous temporary chats per guest, 16 per instance |
| Conversation content | Existing model context limit applies | 4 MiB of UTF-8 session content per chat, also subject to the model context limit |
| MP3 | Keep the per-file limits. Propose 2 stored uploads per guest and 8 per instance | Disabled pending speech-service verification |

All guest and instance file limits span both modes and all tabs. The first
applicable limit wins. Ten current CSV outputs total at most **40 KiB**.
If guests upload all 128 CSVs in Temporary Chat, the files can occupy 128 MiB
of RAM alongside 64 MiB of text across 16 chats. This 192 MiB ceiling
excludes working copies, model memory, Python objects and sandbox overhead.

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
the instance limits. In Temporary Chat, count messages, replies and tool data
as they arrive. Stop the turn at the byte limit and keep prior downloads
available until the session ends.

## Delivery and verification

Fix ASR Pool and ASR Worker retention for existing users before implementing
Temporary Chat. This order addresses audio already left behind by regular
workflows. Text-only chats have no ASR dependency.

Test input cleanup separately from result delivery. OmniChat live voice uses
JSON. Preserve inline SRT for other live clients and allow time for ASR Worker
to download requested SRT files after completion. Test reconnects, retries
and missed completion events. Keep speech disabled in Temporary Chat until
the entire path passes the checks below.

1. **Text and search.** Verify that temporary chats and turns never enter the
   [saved chat store](../app/conversation/store.py). Inspect a fake search
   provider's requests. Reject remote chat, debug traces and unverified public
   routes. Test on-host proxies with a marked 16,000-character message and
   reply. Check that the guest sees the name and access of any off-host TLS
   provider before starting. Separate browser-managed traces from app writes.
2. **Session loss.** Withhold the first reply chunk and press Stop. Compare
   the next model history with the visible turns. Lose the newer tab's close
   signal on reload. Cancel replacement, then select that abandoned session
   and confirm the older tab still works. Separately, replace an open chat
   and try a download in its old tab. Verify the 404, ended notice, removal
   of links and absence of resends. Test two lost close signals, same-tab
   navigation, simultaneous starts, busy chats, idle expiry without traffic
   and restart.
3. **Sandbox Pool.** Enable tools in Temporary Chat and roll back to a pool
   without the storage declaration. Verify that it receives neither code nor
   file bytes. On the candidate build, trace marked Python, Bash, CSV creation
   and inspection through execution, cancellation, a forced crash and
   restart. Fail on any persistent plaintext write, even if later removed.
4. **Files.** With capacity available, upload one CSV and generate ten results
   in each mode. Download all ten twice and compare their contents. Force a
   failure on the next write and confirm the ten files still work. Test the
   20th and 21st results, duplicate names, concurrent final-slot requests,
   wrong owners, mixed modes, expiry during a transfer and interrupted writes.
   Verify the regular chat still reopens and temporary chat links stop working.
5. **Speech.** Trace microphone chunks through [ASR Pool](../app/upstreams/asr/pool.py)
   and uploaded MP3s through the [worker queue](../app/upstreams/asr/worker.py).
   Include transcripts, derived audio and TTS. Test rejection before admission,
   timeout, cancellation, crash, restart and idle cleanup in every service.

Use unique synthetic markers in an isolated test deployment. Check databases
and journals, staging areas, service work directories, logs and browser storage.
Verify encrypted remnants cannot be opened after key loss. Record gaps before
making any retention claim. UI design, changes to existing history and service
deployment are outside this proposal.
