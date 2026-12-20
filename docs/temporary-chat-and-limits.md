# Temporary Chat and storage limits in OmniChat

Temporary Chat is disabled by default. This implementation supports local
text chat, web search and optional local sandbox tools. A verified Cloudflare
route can offer text and search. Speech and disk storage for temporary
outputs remain unavailable. The [verification
steps](#delivery-and-verification) apply before enabling each path.

On the direct local listener, a guest who generates ten files can download
all ten repeatedly. Regular chats keep them until deletion or expiry. In
Temporary Chat, downloads work only while the original tab keeps the chat
open. Reloading or closing the tab ends access. Generating another file
never silently replaces an earlier one.

## What Temporary Chat means

Use **Temporary Chat** as the feature name. It describes how long OmniChat
keeps the conversation. Technical records and external services have their
own retention policies.

**Guest wording**

> **Temporary Chat**
>
> This chat won’t appear in your history. Messages and files are available
> only during this session.
>
> Web searches can send details from this chat to DeepSeek Search.
> **Learn more**

**Learn more** explains that closing or reloading the tab ends access,
that a missed close signal leaves the session to expire after inactivity,
and that downloads remain on the device. It also names the search provider
and explains that technical records may remain.

The [session registry](../app/conversation/temporary.py) lives in one
OmniChat process. The guest cookie identifies the owner across tabs.
SQLite stores a guest ID, a hash of the cookie token and its expiry, even
if the guest only starts temporary chats. It stores no temporary session
key, title, messages, file records, search index or recovery record.
The cookie lifetime limits access. It does not delete guest records.
The browser keeps a second, per-session key in memory. Requests send it in
`X-Temporary-Key`. A separate, single-use replacement token can end an
idle session without giving another tab access to its contents.

Keep temporary content out of persistent storage, including logs, swap,
crash dumps, hibernation images and on-disk caches. Ending a session revokes
access and drops OmniChat's references to messages and files. Process and GPU
memory can still contain data until reuse. Inference caches can retain state
until eviction. OmniChat cannot guarantee a memory wipe.

The host can see content during processing. Technical records may still
show that someone used the service. Saved downloads remain on the guest's
device. Browsers may retain download names, URLs and drafts.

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

## Choosing and ending Temporary Chat

Show a dashed chat bubble in the top right on desktop and mobile.

| Chat state | Bubble | Action |
| --- | --- | --- |
| New regular chat | Unchecked | Start an empty temporary chat |
| Active regular chat or chat opened from history | Hidden | Start a new chat to choose a mode |
| Temporary Chat | Checked throughout the session | End the session and open a new regular chat |

Lock the mode as soon as the guest sends the first message, starts an
upload or starts a voice session. The server must enforce the mode before
accepting content and reject later changes. Removing an upload never
reopens the choice. Existing chats keep their history and retention policy.

Welcome guests to Temporary Chat with the dashed bubble, the title
**Temporary Chat** and the [guest explanation](#what-temporary-chat-means).
On desktop, hide the sidebar and frame the chat in black. Keep the
existing composer and theme. In both modes, show this line below the
composer on desktop and mobile.

> OmniChat is AI and can make mistakes.

Before turning off Temporary Chat, starting another chat or opening a
saved chat in the same tab, show this dialog. Skip it only if the
temporary chat is completely empty.

> **End Temporary Chat?**
>
> Your messages and files will no longer be accessible. Download any
> files you want to keep before leaving.
>
> **Cancel** · **End chat**

Focus **Cancel** when the dialog opens. While a temporary chat has content
or a draft, request the browser’s native warning before a reload or tab
close. Browsers can skip this warning, especially on mobile.

**Cancel** keeps the session, draft and downloads intact. **End chat**
ends the session before opening the requested chat. Never copy temporary
content into a regular chat.

## Data handling

| Data | Regular chat | Temporary Chat |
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

- Switching tabs or downloading a file keeps the session open.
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

### Future temporary output on disk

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

## Configuration

Set policy in [config/settings.json](../config/settings.json). Override
individual keys in `config/local.json` and restart OmniChat. The
[configuration model](../app/config.py) rejects unknown limit names,
nonpositive values, invalid combinations and values above Sandbox Pool
protocol ceilings. Keep the two services on the same protocol version.
One CSV input per message, one published output per reply, the single CSV
writer and the sandbox wire format are fixed implementation constraints.

The browser sends 1,280 PCM16 samples per frame, so `voice_frame_bytes`
must allow at least 2,560 bytes. A generated CSV must fit both the output
limit and the sandbox program containing its rows. Each row, column and
byte limit applies separately. Escaping, Unicode and cell length affect
how much data fits. A file can reach one limit before the others.

The five switches in `temporary_chat` default to false. Both optional
settings for the public route default to `null`.

- `verified_models` restricts temporary sessions to the listed local models.
  Check the pool and each inference worker before listing a model.
- `cloudflare_origin` enables public text and search only when it matches
  `OMNICHAT_PUBLIC_ORIGIN` and `verified_models` is nonempty. Use it only
  after verifying the Cloudflare tunnel described above. The browser asks
  the guest to confirm the Cloudflare notice before creating a session.
  Local and public sessions cannot use each other's keys. A fresh
  [tunnel verification](temporary-chat-deployment.md) for the configured
  origin is required. Losing or replacing that connection ends its public
  sessions. A new connection cannot recover them.
- `enabled` starts the session registry.
  Use one process per store. The LLM Pool URL must use a loopback IP.
  OmniChat checks its own cgroup v2 swap limit, both core limits and the
  process dump filter at startup, before admission and during the session.
  Set `MemorySwapMax=0`, `LimitCORE=0` and
  `CoredumpFilter=0x0`. If these checks fail, regular chat stays available.
  Every installation requires the same user's `llm-pool.service` in
  `app.slice` and persistent masks in `/etc/systemd/system` for `hibernate`,
  `hybrid-sleep` and `suspend-then-hibernate`. OmniChat checks every live
  worker and requires at least one. Loss of those protections ends all
  temporary sessions. Check the actual inference hosts, GPU and disk
  caches, logs and request traces for every model before listing it.
- `python`, `bash`, `csv_upload` and `create_csv` independently allow
  features within the existing [local sandbox configuration](local-python-pilot.md).
  Enable at least one authorized reader when allowing CSV input. A missing
  or incompatible pool cannot run a job or receive its payload.
- Search uses the existing DeepSeek configuration. The model can send
  queries to the provider when a search key is configured. Remote chat
  inference, developer traces and voice remain unavailable.

## Current limits

| Resource | Default |
| --- | --- |
| [Text and attachments](../app/main.py) | 16,000 characters per message and one explicit CSV file ID per message |
| [CSV upload](../app/attachments/inspection.py) | 1 MiB, 10,000 rows, 128 columns and 30 seconds to upload |
| [Generated CSV](../app/tools/create_csv.py) | 4 KiB, 128 rows and 128 columns, one published file per reply |
| [Python and Bash](../app/tools/run_python.py) | 4 KiB per program and eight calls shared per reply |
| [MP3](../app/conversation/transcription.py) | 128 MiB, two hours and five minutes to upload |
| [Web search](../app/conversation/tool_selection.py) | Four calls per reply, eight seconds per search, 96 query characters before filters, five results per search |

[CSV expiry](../app/conversation/store.py) follows guest expiry or 30 days
without a chat update. An hourly sweep skips busy chats. Removing an idle
conversation from memory after 24 hours does not delete SQLite history.
The 365-day guest lifetime limits access. It does not schedule deletion
of saved chats or transcripts. The [upload client](../static/src/api-client.js)
sends percent-encoded CSV and MP3 names in `X-Upload-Name`. The server
rejects the old `?name=` interface. Keep headers out of request logs.

## Shared capacity

[Reservations](../app/attachments/service.py) count saved files, pending
writes, temporary files and storage awaiting cleanup. Uploads and generated
outputs have separate guest allowances. A full guest or instance budget
blocks the next write while preserving existing downloads.

| Resource | Regular chat | Temporary Chat |
| --- | --- | --- |
| CSV uploads | 10 per guest | Same shared guest allowance |
| Generated results | 20 per chat, 40 per guest | Same shared allowances |
| CSV files across all guests | 128 per instance | Same shared pool |
| CSV retention | Keep the current expiry policy | End of session at the latest |
| Session capacity | Saved chats keep their existing lifecycle | 2 simultaneous temporary chats per guest, 16 per instance, up to 14 public |
| Conversation content | Existing model context limit applies | 4 MiB of UTF-8 session content per chat, also subject to the model context limit |
| MP3 | 2 outstanding inputs per guest and 8 per instance | Disabled pending speech-service verification |

The public cap (`temporary_public_sessions_total`) must stay below the
instance cap. A full public allocation leaves two local slots at the
defaults. OmniChat checks both caps before creating a guest row. Replacing
an idle session on the same route consumes no extra slot.

An MP3 occupies a slot during upload, inspection and the wait for a job.
Queued and running jobs keep their slots. On completion or failure, OmniChat
removes its input copy and keeps the job record, transcript and summary.
An unused input expires after `mp3_unclaimed_s` (one hour by default).
OmniChat checks at startup, before admission, after jobs finish and every
`mp3_sweep_s` (60 seconds by default). If removal fails in `<database>.audio`,
the file counts against instance capacity until cleanup succeeds. Failed
removals in the old shared directory require [manual cleanup](audio-transcription-testing.md#mp3-inputs-on-upgrade).
The worker manages its own copy.

All guest and instance file limits span both modes and all tabs. The first
applicable limit wins. Ten current CSV outputs total at most **40 KiB**.
If guests upload all 128 CSVs in Temporary Chat, the files can occupy 128 MiB
of RAM alongside 64 MiB of text across 16 chats. This 192 MiB ceiling
excludes working copies, model memory, Python objects and sandbox overhead.

Output reservations also enforce **50 MB per file and 250 MB per chat**,
with 500 MB per guest and 2 GB per instance across both modes.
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
A saved chat over a new limit remains readable. Starting a new chat or opening
another tab cannot reset a guest's budget. A new guest cookie cannot reset
the instance limits. In Temporary Chat, count messages, replies and tool data
as they arrive. Stop the turn at the byte limit and keep prior downloads
available until the session ends.

## Delivery and verification

Text-only chats have no ASR dependency. The ASR Pool and ASR Worker cleanup
changes for regular workflows do not establish temporary speech retention.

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
6. **Chat mode.** On desktop and mobile, start with a message, an upload
   and a voice session in separate chats where supported. Verify that the
   regular chat loses the bubble and the server rejects mode changes.
   Reopen a saved chat and repeat the check. In Temporary Chat, test both
   dialog actions with a pending draft and a downloadable file. Verify
   that leaving an empty chat skips the dialog. Check the disclaimer in
   both modes.

Use unique synthetic markers in an isolated test deployment. Check databases
and journals, staging areas, service work directories, logs and browser storage.
Verify encrypted remnants cannot be opened after key loss. Record gaps before
making any retention claim. Changes to existing history and service
deployment are outside this implementation.
