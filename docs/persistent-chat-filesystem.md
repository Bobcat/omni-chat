# A persistent filesystem per chat

**The harness provides an empty directory structure and otherwise leaves
file management to the user and the model.** It carries out their file
operations, persists changes and enforces access, isolation and storage
limits. Add further behavior only when a concrete problem justifies it.

Each chat has one filesystem. All models available in that chat use the
same paths, permissions, upload notices and download syntax. Switching
models preserves the files.

The persistent directories are independent of messages, turns, tool calls
and the selected [history mode](archive/model-context-and-tools.md). Only `/tmp/`
resets after each call.

## Access by profile

On the direct local listener, a remote model can edit a file in `/output/` that a
local model created, and vice versa.

The public profile supports local models only. Public file access is off
by default. Enable `OMNICHAT_PUBLIC_FILES=1` after updating Sandbox Pool.
This requires a loopback LLM Pool endpoint and the existing sandbox
settings (`OMNICHAT_RUN_PYTHON=1`, plus `OMNICHAT_RUN_BASH=1` for Bash).
The tunnel must connect to the configured loopback listener with the host
from `OMNICHAT_PUBLIC_ORIGIN` and a single `X-Forwarded-Proto: https` header.
OmniChat checks the origin on writes and voice connections.

OmniChat labels each sandbox job `local` or `public`. Both use the same
authenticated socket and execution limits. Sandbox Pool runs one job at
a time. Public jobs can occupy seven of the eight waiting places.

Before opening OmniChat to the general public, document separately how
to handle illegal content in conversations, uploads and generated files.

## How a saved chat finds its files

Use the existing `chats.id` UUID as the directory name. Keep `files/`
beside the [configured SQLite database](../app/main.py), private to the
OmniChat service account. SQLite records chat ownership and history.
No table of individual files is needed.

With the default database location, two saved chats could look like this.

```text
~/.local/share/omni-chat/
├── chats.sqlite3
└── files/
    ├── <chat-a-uuid>/
    │   ├── input/
    │   │   └── januari.csv
    │   └── output/
    │       └── totalen.csv
    └── <chat-b-uuid>/
        ├── input/
        └── output/
            └── totalen.csv
```

For each file operation, [look up the chat](../app/conversation/store.py)
by both owner ID and chat ID. Use the UUID from the matching row to select
the directory. A missing row denies access. This keeps the two copies of
`totalen.csv` separate even when one guest owns both chats.

OmniChat creates the directories on the first upload or sandbox call. Reopening a
chat loads its history without starting a sandbox. The next tool call
finds the same directory even after a server restart. Temporary Chat
has no directory here.

The [chat store](../app/conversation/store.py) deletes the chat and
records its UUID in `pending_file_deletions` in the same SQLite transaction.
Once the directory is gone, it removes that entry. It retries pending
deletions on startup and during the hourly cleanup.

## Retention and privacy

All saved chats belonging to a guest share one inactivity timer.
Access expires after **365 days** by default. On startup and once an hour,
OmniChat deletes expired guest records and their saved chats. It records
the file deletions in the same transaction, then removes each chat's
directory under its file lock.

Sending a message, uploading a file or downloading a file in any regular
chat renews both the server expiry and the browser cookie. Background
requests and activity in Temporary Chat leave this timer unchanged.
Clearing the cookie ends access immediately and leaves the server's
deletion date unchanged.

A spoken message renews the server deadline before the `spoken_turn`
event. The browser then requests a cookie with the remaining lifetime
over HTTP. Connecting the microphone or requesting that cookie alone
leaves the deadline unchanged.

[Temporary Chat](#temporary-chat) has its own inactivity timer, set to
**30 minutes** by default. Messages, uploads and downloads in that session
reset only its timer.

[Backup retention](https://cheatsheetseries.owasp.org/cheatsheets/Multi_Tenant_Security_Cheat_Sheet.html#6-file-storage-blob-isolation)
and [encryption at rest](https://cheatsheetseries.owasp.org/cheatsheets/Cryptographic_Storage_Cheat_Sheet.html)
remain open deployment decisions.

### Privacy & data dialog

The server fills in both periods in the [dialog](../static/index.html)
from `limits.guest_days` and `limits.temporary_idle_s` when it serves the
page. The examples below use the defaults.

**Regular chats**

> OmniChat saves your chats, uploaded files and generated files on the
> server. After 365 days of inactivity, OmniChat deletes all your saved
> chats and their files. Use × to delete a chat and its files at any time.

**Temporary Chat**

> OmniChat keeps messages and files in memory for this session. Access
> ends when you close or reload this tab or after 30 minutes of inactivity.

Under **Learn more**, explain what renews the timer for regular chats.

> Sending a message, uploading a file or downloading a file in any regular
> chat restarts the period for all your saved chats. Temporary Chat leaves
> this period unchanged. Clearing your browser cookies removes your access.
> Your data stays on the server until the retention period ends.

Keep the details about tool history, later model access, downloaded
copies and what happens if the server misses the tab-close signal.
[Version 3 of the notice](../static/src/app.js) ensures public visitors who
chose **Do not show again** see the revised notice once more.

## What the sandbox sees

Start each chat with three empty directories. Give Python and Bash the
same paths on every call.

| Path | Who can write | Lifetime |
| --- | --- | --- |
| `/input/` | The user uploads files. Tools have read-only access. | Current chat |
| `/output/` | Tools can create, read, edit, rename and delete files and subdirectories. | Current chat |
| `/tmp/` | Tools can write scratch files. | One tool call |

The model decides how to organize its work. A file in `/output/tmp/`
survives the call just like any other output. The harness creates no
per-turn directories and assigns no special meaning to names.

Deleting a chat removes its files. In Temporary Chat, keep files in
session memory and discard them when the session ends.

## Uploads

The **+** button opens the file picker. Show the selected files above
the message field and let the user remove them individually. Selecting
files keeps them in the browser and creates no chat on the server.

**Send** requires message text. Create the chat if needed and upload
the remaining files, one at a time. In a saved chat, send raw bytes to
`PUT /api/conversations/{chat_id}/input/{name}`. Enforce the size limit as
bytes arrive. Stage uploads in a private area of the chat directory,
outside `/input/` and `/output/`. [Temporary Chat](#temporary-chat)
keeps uploads in session memory throughout the transfer.

If an upload fails, keep the draft and retry only the outstanding files.
A check mark identifies files already saved to this chat. Removing one
from the draft leaves the saved file in `/input/`.

Once all uploads succeed, send the saved chat's message to
`POST /api/conversations/{chat_id}/messages`. Include the names returned
by the server, for example `"uploads": ["januari.csv", "februari.csv"]`.
Check that each file exists in this chat before adding the paths to the
upload notice. Include earlier successes still in the draft.

## What the model sees

### System prompt on every request

When file access is enabled, include the [file instructions](../app/prompts.py)
on every request, including each round of a tool loop. They describe the
directories and shared limits and explain discarded and unconfirmed saves.

```text
/input/   Read-only uploads for this chat.
/output/  Read and write files here to keep them across calls and turns.
/tmp/     Cleared after each tool call (256 KiB).
```

The same instructions tell the model how to offer a download.

```text
To offer a download, write [Download](<attachment:/output/filename>).
```

### System message for the current turn

The [controller](../app/conversation/controller.py) puts the clock in a
`system` message immediately before the user message. Append only the paths
of files uploaded with that message. Omit the upload block when there are
no new files.

```text
Files uploaded with the current user message:
- /input/januari.csv
- /input/februari.csv
```

Keep one copy in place throughout the tool loop. Build a fresh message on
the next turn. If the model cannot preserve system message order, the
[LLM client](../app/upstreams/llm/client.py) appends their text to
`instructions` and removes them from `messages` for that request.

The model can inspect the directories itself. A running tool keeps its
original view. Calls started after an upload commits see the new file.

## Downloads

In saved chats, open **Files** to download current uploads and generated files.
In replies, the model decides which files to offer and writes the links. The harness
never picks a file, ranks candidates or adds a download link.
The frontend recognizes download links under `attachment:/output/` only.
Angle brackets let Markdown handle spaces in names. Before sanitizing
the HTML, translate matching Markdown links into saved chat download URLs
or [Temporary Chat](#temporary-chat) download actions.
Decode each path component once, validate it and encode it for the API.
Keep the sanitizer's URL restrictions. The server checks ownership on
every download and resolves the once-decoded path inside that chat's
`/output/` directory.

For example, the model can write
`[Download](<attachment:/output/rapporten/maart 2026.csv>)`.
The browser requests `GET /api/conversations/{chat_id}/output/rapporten/maart%202026.csv`
when the user follows the link. OmniChat opens the file under the chat
lock, then releases the lock before streaming the bytes. A download
already in progress keeps reading the version it opened.

Saving a file is independent of the assistant reply. Once a tool call has
saved its changes, a missing link, interrupted reply or stopped voice
playback leaves those changes intact.

## Temporary Chat

Start a temporary session before choosing files. The session offers files
when the [profile](#access-by-profile) allows them and Python or Bash is
enabled for Temporary Chat. Only local models can use a temporary session.
Public sessions also require the matching `temporary_chat.public_origin`,
a list of verified local models and confirmation of the privacy notice.

The browser sends the guest cookie and the tab's `X-Temporary-Key` on
each request. It puts the percent-encoded relative path in `X-File-Path`
so neither the key nor the filename appears in the request URL.

| Action | Request |
| --- | --- |
| Upload | `PUT /api/temporary/input` with the raw bytes. Retry with `X-Replace-File: true` only after confirmation. |
| Send | `POST /api/temporary/messages` with the same `uploads` list as a saved chat. |
| Download | `POST /api/temporary/output` when the user follows a model-written link. The browser saves the response using the final component of the path. |

Each [session](../app/conversation/temporary.py) handles one upload,
reply or download at a time. Within a reply, Python and Bash share a
lock. Both see the same inputs and the last complete output tree.
The message timeout also applies to each temporary upload (30 seconds
by default). Stopping before the upload completes keeps the old file.

Ending or expiring a session cancels its active operation and clears
its files. Replacing an idle session clears its files too.
Restarting OmniChat drops all temporary sessions.
The guest record can remain in SQLite. No chat row or file directory
is created. Copies the user downloaded stay on their device.

## Paths and replacement

Reject uploads with a directory path. Normalize the filename to Unicode
NFC before validation and conflict checks. Use that spelling in `/input/`
and the upload notice.
If the name exists in `/input/`, return HTTP 409 unless the user has
confirmed replacement. Show the conflict and retry only with permission.
Saved chats use `?replace=true`. Temporary Chat uses `X-Replace-File: true`.
Replace the file only after the [filesystem checks](#filesystem-checks) pass.

Keep the exact names tools write in `/output/`. Tools can overwrite files.
There are no automatic suffixes, aliases or hidden versions.

A link refers to the current contents of its path. Overwriting the file
changes what an old link downloads. Deleting it makes the link unavailable.
This also means that rerunning an old script can read different inputs.

## Storage and isolation

OmniChat stores the files and runs tools through Sandbox Pool. Check chat
ownership before every transfer in both profiles.

When a remote model is selected, its provider receives the paths of new
uploads. Tool results can also expose filenames and file contents, even
in **None**. The provider has no direct access to the storage directory.

The transfer uses the existing authenticated Sandbox Pool socket.
Keep the server-side guest ID as the queue key. After admission, copy the
authorized files into isolated storage for the call. Mount uploads read-only.
Keep permanent storage outside the sandbox. Apply the same
[persistence rules](#when-to-save-changes) to writes, renames and
deletions under `/output/`.

If the required isolation is unavailable, leave file access disabled.

### Concurrent tool calls

Use one lock per chat for `bash`, `run_python`, upload commits and chat
deletion. For chats with file access, it replaces the
[per-reply lock](../app/conversation/tool_selection.py). Acquire it before
reading the files and requesting sandbox admission. Keep it until the
save or discard finishes, even if the caller cancels during a save.
Stage uploads outside the lock. Under the lock, recheck ownership, name
conflicts and quotas before publishing an upload. Deleting a chat must
prevent pending work from recreating it. Other chats and tools such as
`web_search` can run in parallel.

## Storage and transfer limits

Each call can receive **64 MiB** of file contents across `/input/` and
`/output/` combined. A single file can use the entire allowance. Count up
to 256 files and directories across both trees, excluding the two roots.
Allow up to 16 components below either root and 1,024 UTF-8 bytes per
relative path, including the `input/` or `output/` prefix.

Check the limits twice. At admission, budget for both trees on the way in
and a full replacement of `/output/` on the way back. After execution,
count the unchanged inputs and the new outputs together. Reject the
whole replacement if the next call could not receive it. An empty
replacement means the tool deleted all outputs. Apply the same limits
when accepting uploads.

The pool reserves space for both transfers and 16 MiB for control files
within its 160 MiB staging area. The guest has separate bounded mounts
for the two trees and 256 KiB of scratch space in `/tmp/`.

Each public guest can store **256 MiB** of uploads and generated files
across saved chats. All saved chats together, including local chats,
can store **10 GiB**. Set `limits.public_guest_file_bytes` and
`limits.total_file_bytes` in `config/local.json` to change those defaults.
The last **512 MiB** of the total are reserved for local writes
(`limits.local_file_reserve_bytes`). A public write can increase total
usage up to **9.5 GiB**. Above that level, public users can still delete
files and replace them with files of the same size or smaller.

OmniChat counts file contents in the published trees. At startup it
rebuilds the totals from file sizes. A replacement counts only the change
in size. The limit check and rename run under one lock across chats.
Deletion releases space after the directory is gone. Allow additional
disk space for filesystem metadata, SQLite and unfinished replacements.

| Saved chat transfers | Concurrent total | Public maximum | Default deadline |
| --- | ---: | ---: | ---: |
| Uploads | 4 | 3 | 30 seconds (`limits.message_timeout_s`) |
| Downloads | 8 | 7 | 5 minutes (`limits.download_timeout_s`) |

A public upload waits for a public place before taking a shared one.
If all eligible download places are busy, OmniChat returns HTTP 503
before opening the file. A download keeps its version open until it
finishes, disconnects or times out. Replaced or deleted versions can
therefore hold up to another 512 MiB on disk during downloads.

Each Temporary Chat can hold **128 MiB of file contents** during a
replacement. Up to 64 MiB can be in the current tree and up to 64 MiB in
one upload or incoming output tree. The [client](../app/upstreams/sandbox/files.py)
reads one file at a time. It checks the remaining allowance before
reading each file. Python objects and transport buffers use additional
memory. The separate `temporary_content_bytes` limit covers conversation
content (4 MiB by default).

## Security

**Treat every file in a chat as untrusted.** A tool can write the same
bytes a user could upload. By default, apply every file check to both
uploads and files that tools create or change. [Directory permissions](#what-the-sandbox-sees)
determine who can write where.

Accept any file format and preserve the bytes. A user may want to repair
a malformed CSV. The harness never automatically extracts text, renders
pages, runs OCR or summarizes files. The model decides when to inspect or
transform a file. Parse file contents only inside the sandbox.

### Filesystem checks

- Keep chat files outside the web root. Give each tool call access only
  to the current chat's files.
- Enforce the [storage and transfer limits](#storage-and-transfer-limits).
- Validate each file and directory name separately. In phase 2, allow
  1–255 UTF-8 bytes of printable characters (Python's `str.isprintable()`).
  The only allowed space is U+0020. Reject `.` and `..` as whole names.
  Exclude path and URL delimiters (`/`, `\`, `%`, `#`, `?`), Markdown
  delimiters and escapes (`<`, `>`, `|`, `;` and the backtick) and shell
  wildcards (`*`, `[`, `]`). Names such as `Q&A.pdf` and `sales+returns.csv`
  are valid. Treat names in the upload notice as untrusted data.
- Accept only regular files and directories. Reject symlinks in any path
  component, hard-linked files, special files and paths that escape the
  allowed directory.
- A path can change between a check and a later open. Enforce the path
  restrictions at open time. On Linux, use a directory descriptor with
  [`openat2`](https://man7.org/linux/man-pages/man2/openat2.2.html),
  `RESOLVE_BENEATH` and `RESOLVE_NO_SYMLINKS`. Check the type without
  opening devices or blocking on pipes. Read only the file you checked.

This follows the [OWASP path traversal guidance](https://cheatsheetseries.owasp.org/cheatsheets/Path_Traversal_Prevention_Cheat_Sheet.html#symbolic-links-and-race-conditions)
and [SEI CERT FIO32-C](https://wiki.sei.cmu.edu/confluence/pages/viewpage.action?pageId=87152343).

### Downloads and residual risk

Serve files as `application/octet-stream` with `X-Content-Type-Options: nosniff`,
`Cache-Control: no-store` and [`Content-Disposition: attachment`](https://www.rfc-editor.org/rfc/rfc6266.html)
with a safely encoded filename.

A replacement can have the same size and modification time. To prevent a
resumed download from mixing two versions, stream the whole file from one
open descriptor. Ignore `Range` and `If-Range`, send `Accept-Ranges: none`
and omit `ETag` and `Last-Modified`.

The sandbox protects the server during execution. A downloaded file can
still harm the user who opens it, for
example through a [spreadsheet formula](https://owasp.org/www-community/attacks/CSV_Injection).
OmniChat leaves formulas intact.

### OWASP guidance

The table compares both profiles with OWASP guidance on
[file uploads](https://cheatsheetseries.owasp.org/cheatsheets/File_Upload_Cheat_Sheet.html)
and [storage isolation](https://cheatsheetseries.owasp.org/cheatsheets/Multi_Tenant_Security_Cheat_Sheet.html#6-file-storage-blob-isolation).

| OWASP guidance | Uploads (`/input/`) | Generated files (`/output/`) | Rationale |
| --- | --- | --- | --- |
| Check ownership on every operation | Yes | Yes | A chat ID alone grants no access. |
| Store files outside the web root | Yes | Yes | Prevent direct access through the static file server. |
| Validate filenames and paths | Yes | Yes | Keep each operation inside its allowed directory. |
| Limit file size and storage use | Yes | Yes | Apply the [storage and transfer limits](#storage-and-transfer-limits) to both trees together. |
| Generate storage names on the server | No | No | Users and tools refer to files by their chosen names. |
| Allow only listed extensions | No | No | The filesystem accepts unknown formats. |
| Check that contents match the extension | No | No | Users can inspect and repair malformed files. |
| Scan for known malware | No | No | Both profiles leave a [risk to the recipient](#downloads-and-residual-risk). |

Two Level 2 requirements in
[OWASP ASVS 5.0.0, chapter 5](https://github.com/OWASP/ASVS/blob/v5.0.0/5.0/en/0x14-V5-File-Handling.md)
remain unmet.

- **5.2.2** requires checking every accepted file against its expected
  extension and format at Level 2. Level 1 allows a narrower check for
  files used to make business or security decisions.
- **5.4.3** requires antivirus scanning of untrusted files before download.
  Malware scanning is deferred for both profiles. If introduced later,
  apply the same download policy to regular and temporary chats.

## Example of a download in a later turn

1. The user asks for totals by product. The model calls `run_python` to
   read the two uploads and write `/output/totalen.csv`.
2. OmniChat saves the file before returning success to the model.
   The assistant replies “Done!”
3. The user reopens the chat and asks for the link. In **None**, the model
   sees the conversation text without the earlier program or tool result.
   It can run `ls -l /output/` to find the file. If several files look
   plausible, it can inspect them or ask the user.
4. The model writes the following reply.

   ```markdown
   [Download the totals](<attachment:/output/totalen.csv>)
   ```

## Sandbox utilities and file persistence

### Bash commands

Extend the Bash image in Sandbox Pool independently of filesystem support.
Once the utilities are available, update OmniChat's `bash` tool description.
The model can use them through the existing tool. Bash already supports
globbing, including recursive matches with `shopt -s globstar`.

| Purpose | Utilities |
| --- | --- |
| Already available | `awk`, `cat`, `grep`, `head`, `sed`, `tail`, `wc` |
| Inspect files and directories | `ls`, `find`, `stat`, `du` |
| Manage files and directories | `cp`, `mv`, `rm`, `mkdir`, `rmdir`, `touch` |
| Compare files | `diff`, `cmp` |
| Process data | `sort`, `uniq`, `cut`, `tr`, `paste`, `jq` |
| Work with paths | `basename`, `dirname`, `realpath` |
| Pipe output and build commands | `tee`, `xargs` |
| Work with time | `date`, `sleep` |

### Image size

Include the 24 additional utilities and `jq`. Defer `file`. Adding it with
its libraries and magic database would exceed the **32 MiB** limit.
Sandbox Pool builds the image for each call.

| Bash image | Estimated size |
| --- | ---: |
| Current | 16.31 MiB |
| Current plus 24 utilities | 23.22 MiB |
| Current plus 24 utilities and `jq` | 24.16 MiB |
| Current plus 24 utilities and `file` | 31.80 MiB |
| Current plus 24 utilities, `jq` and `file` | 32.74 MiB |

These estimates sum the pinned image files, Ubuntu 24.04 binaries and
their additional shared libraries. The `file` estimates include `magic.mgc`.
On this system, `sort` requires `libcrypto.so.3`, which adds about 5 MiB.
Verify the size of the built image before deployment.

### Modification times

Preserve each file's modification time (`mtime`) when copying it into the
sandbox and saving it back. A fresh call should see the same ordering
with `ls -lt`. Keep deliberate timestamp changes made with `touch`.
Do not add per-file metadata about the model, turn or tool call.

### When to save changes

Use the execution status from Sandbox Pool for both Bash and Python.
The harness never interprets individual commands or their exit codes to
decide which files to keep.

| Result | Changes under `/output/` |
| --- | --- |
| `exited` with any exit code from 0 to 255 | Save the changes if all [filesystem checks](#filesystem-checks) pass. |
| `stopped` due to cancellation, timeout or output limit | Discard the changes. |
| Sandbox failure, including a memory kill | Discard the changes. |
| Any filesystem check fails | Discard the changes. |

Keep the program's exit status and errors intact. Add a `files` field to
the tool result only when OmniChat discards changes (`"discarded: <reason>"`)
or cannot confirm the save (`"unknown"`). Omit the field on a successful
save, even if the program exited with an error.

[OmniChat](../app/files.py) writes the complete replacement in a private
directory called `.new` beside `output`. It syncs the files and directories,
checks ownership again and swaps the two directories in one operation
using Linux `RENAME_EXCHANGE`. If the filesystem refuses the swap, the
old output stays in place.

OmniChat syncs the chat directory before removing the old tree. If that
sync fails, it keeps both trees and reports `files: unknown`. After a
crash, `output` contains the complete old or new tree. On startup and
before the next tool call, OmniChat checks both directories and syncs
their parent before removing any leftover `.new`.

For example, the following script writes a sorted file and then compares
it with its input.

```bash
sort /input/origineel.csv > /output/gesorteerd.csv
diff /input/origineel.csv /output/gesorteerd.csv
```

If the files differ, `diff` returns 1 and the sorted file survives. `cmp`
uses the same exit code for differences. An uncaught Python exception can
also leave a partially written file. Report the exception to the model
even when the changes persist.

## Implementation phases

Update and deploy Sandbox Pool and the OmniChat client together whenever
the socket protocol changes. Phase 2 requires `files_size` on every
request, including calls with no files. Test both tools through the
client in each phase.

**Preparation. Remove obsolete Sandbox Pool profiles.** Check that no
client still uses the `csv` or `mp3` inspection profiles or the fixed
`/input.csv` path. Remove both profiles and the special handling of
`/input.csv` in Python and Bash. Remove `ffprobe`, its installation and
verification steps, and the obsolete configuration, tests and documentation.
Verify that Python and Bash still run with all isolation checks in place.

1. **Bash commands.** Add the [utilities](#bash-commands) to Sandbox Pool.
   Verify the image size and run the commands in isolation. Update OmniChat's
   `bash` tool description once the commands are available.
2. **Sandbox filesystem.** Give Python and Bash the same three directories
   in Sandbox Pool. Transfer files only after admission. Mount `/input/`
   read-only, return changes under `/output/` and clear `/tmp/` after each
   call. Test the [filesystem checks](#filesystem-checks) at transfer time.
3. **Persistent chat files.** Start with regular chats on OmniChat's
   local listener. Use separate commits for 3a and 3b.
   - **3a. Per-chat storage.** Add the three directory descriptions to the
     system prompt. Apply the [per-chat lock](#concurrent-tool-calls) and
     [persistence rules](#when-to-save-changes). Verify that files survive
     reopening the chat and switching models. Delete them with the chat.
     Check how models handle a partial write before a Python exception,
     a saved file after `diff` exits with 1, an output-limit stop and a
     rejected replacement that leaves the old file in place.
   - **3b. Atomic saves.** Write and sync the complete new output tree in a
     private sibling directory. Swap it with `output/` in one operation
     using [`RENAME_EXCHANGE`](https://man7.org/linux/man-pages/man2/rename.2.html).
     Sync the parent directory and clean up the old tree. Test crashes
     before and after the swap. On restart, remove any staging directory
     left behind. The chat must see either the complete old tree or the
     complete new one.
4. **Downloads.** Add the link syntax to the system prompt. Render the
   model's links in OmniChat. Check ownership and the path on each download.
   Have Python write a CSV from sample data in the script. Reopen the chat
   in **None**, ask for a link and verify the downloaded bytes.
5. **Uploads.** Add the [file picker](#uploads) to OmniChat. Verify that
   no chat or upload starts before **Send**. Test [name conflicts](#paths-and-replacement)
   after NFC normalization. Check that tools can read the original bytes and
   that the [upload notice](#system-message-for-the-current-turn)
   appears only in the current turn. Test the
   [two-upload example](#example-of-a-download-in-a-later-turn).
6. **Temporary Chat.** Keep files in session memory in OmniChat. Verify
   that files never reach persistent storage and disappear when the
   session ends.
7. **Public profile.** Implement [automatic deletion and the updated
   privacy notice](#retention-and-privacy) together. Verify which actions
   renew each timer and that expiry removes only the affected guest's
   chats and files. Enforce the global storage limit alongside
   the [per-guest and per-chat limits](#storage-and-transfer-limits).
   Enable file access for public chats in OmniChat and admit their jobs
   in Sandbox Pool. Verify isolation between guests. Allow only local
   models through the public URL.

## Lines of code by phase

After each phase is approved or merged, record the totals and commit
hashes for both repositories. Count Python in `app/` and `sandbox_pool/`
and JavaScript in `static/src/`. Exclude tests, `static/src/vendor/`,
generated code (including `tts_pb2.py`), blank lines and comment-only lines.

For **3b**, record the net change from 3a alongside the backend total.
Aim for **+50 backend LOC**. Justify any excess in the review. Use up to
**+80** only if a smaller implementation cannot preserve the safety
guarantees.

| Phase | Backend LOC | Frontend LOC | Sandbox LOC | Commit hashes |
| --- | ---: | ---: | ---: | --- |
| 0. Baseline | 2,907 | 2,455 | 1,618 | [OmniChat `3bfd56b`](https://github.com/Bobcat/omni-chat/commit/3bfd56bffb36aa44de5dc659fc7226688efff6f4) · [Sandbox Pool `f45cae9`](https://github.com/Bobcat/sandbox-pool/commit/f45cae91fcdb1d3261eeae9ceffa015f2070535f) |
| Preparation. Remove obsolete Sandbox Pool profiles | 2,906 | 2,455 | 1,511 | [OmniChat `2908ba0`](https://github.com/Bobcat/omni-chat/commit/2908ba092b663790933666a2e7a8f5305dc80478) · [Sandbox Pool `215dd40`](https://github.com/Bobcat/sandbox-pool/commit/215dd406ae63cb0033986d78c20e14500b464857) |
| 1. Bash commands | 2,910 | 2,455 | 1,540 | [OmniChat `274e63d`](https://github.com/Bobcat/omni-chat/commit/274e63d22f1c5c1559f83aa1373701e9d529b8da) · [Sandbox Pool `87ad13f`](https://github.com/Bobcat/sandbox-pool/commit/87ad13f6ed438fa0d5ffb577c12e489fcf9c5de8) |
| 2. Sandbox filesystem | 2,998 | 2,455 | 1,796 | [OmniChat `e075992`](https://github.com/Bobcat/omni-chat/commit/e0759927efdf7dfcc44acecdca7781fde20bd7b8) · [Sandbox Pool `6f3e507`](https://github.com/Bobcat/sandbox-pool/commit/6f3e507d99a7ffb876dea60b027554bc9d947181) |
| 3a. Per-chat storage | 3,271 | 2,455 | 1,796 | [OmniChat `fb97381`](https://github.com/Bobcat/omni-chat/commit/fb9738187be031d3168d6f70efe8a15001e5e438) · [Sandbox Pool unchanged at `fb8919f`](https://github.com/Bobcat/sandbox-pool/commit/fb8919f028fda188c56610088db6c7ffa4d2c429) |
| 3b. Atomic saves | 3,307 (+36) | 2,455 | 1,796 | [OmniChat `ccd1a8e`](https://github.com/Bobcat/omni-chat/commit/ccd1a8ee7a9343fe7435587be8ce3ffcd41c7ca7) · [Sandbox Pool unchanged at `fb8919f`](https://github.com/Bobcat/sandbox-pool/commit/fb8919f028fda188c56610088db6c7ffa4d2c429) |
| 4. Downloads | 3,364 | 2,486 | 1,796 | [OmniChat `e8a17ae`](https://github.com/Bobcat/omni-chat/commit/e8a17ae1048a67bfe2cefa1e55eb7a3989228998) · [Sandbox Pool unchanged at `fb8919f`](https://github.com/Bobcat/sandbox-pool/commit/fb8919f028fda188c56610088db6c7ffa4d2c429) |
| 5. Uploads | 3,495 | 2,579 | 1,796 | [OmniChat `133381a`](https://github.com/Bobcat/omni-chat/commit/133381acb3ebf51a8744869674c970622fd3a83c) · [Sandbox Pool unchanged at `fb8919f`](https://github.com/Bobcat/sandbox-pool/commit/fb8919f028fda188c56610088db6c7ffa4d2c429) |
| 6. Temporary Chat | 3,629 | 2,627 | 1,796 | [OmniChat `3f243c3`](https://github.com/Bobcat/omni-chat/commit/3f243c3748ce184dc333f14f2134d2189c7139d8) · [Sandbox Pool unchanged at `fb8919f`](https://github.com/Bobcat/sandbox-pool/commit/fb8919f028fda188c56610088db6c7ffa4d2c429) |
| 7. Public profile | 3,798 | 2,620 | 1,801 | [OmniChat `afc880c`](https://github.com/Bobcat/omni-chat/commit/afc880c16b00ec2e16711052b4ad4b1c6ad18af5) · [Sandbox Pool `8986829`](https://github.com/Bobcat/sandbox-pool/commit/89868293892a46695758def9332ea7517ff3d966) |
