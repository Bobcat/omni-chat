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

Start with sandbox and filesystem access on the direct local listener.
In the local profile, a remote model can edit a file in `/output/` that a
local model created, and vice versa.

The public profile will gain sandbox and filesystem access in a later
rollout. It supports local models only. The server must reject remote
model requests through the public URL even after file access is enabled.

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

## What the model sees

### System prompt on every request

When file access is enabled, include this fixed block in the system prompt
(`instructions`) on every request, including each round of a tool loop.

```text
/input/   Read-only uploads for this chat.
/output/  Read and write files here to keep them across calls and turns.
/tmp/     Cleared after each tool call.

To offer a download, write [Download](attachment:/output/filename).
```

### System message for the current turn

The [controller](../app/conversation/controller.py) puts the clock in a
`system` message immediately before the user message. Append only the paths
of files uploaded with that message. Omit the upload block when there are
no new files.

```text
New uploads:
- /input/januari.csv
- /input/februari.csv
```

Keep that message throughout the current tool loop. Build a fresh one on the
next turn. If the model cannot preserve the position of system messages,
the [LLM client](../app/upstreams/llm/client.py) appends their text to
`instructions` and removes them from `messages` for that request.

The model can inspect the directories itself. An upload that arrives while
a tool is running becomes available to the next call. The running call
keeps its original view.

## Downloads

The model decides which files to offer and writes the links. The harness
never picks a file, ranks candidates or adds a download link.
The browser recognizes download links under `attachment:/output/` only.
The server checks chat ownership and resolves the path inside that chat
on every download.

Saving a file is independent of the assistant reply. Once a tool call has
saved its changes, a missing link, interrupted reply or stopped voice
playback leaves those changes intact.

## Paths and replacement

Use the uploaded basename after validation. A second upload to the same
path replaces the file after successful validation. Warn the user before
replacement. A tool can likewise overwrite a path in `/output/`.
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

The proposed transfer uses the existing authenticated Sandbox Pool socket.
Keep the server-side guest ID as the queue key. After admission, copy the
authorized files into isolated storage for the call. Mount uploads read-only.
Keep permanent storage outside the sandbox. Apply the same
[persistence rules](#when-to-save-changes) to writes, renames and
deletions under `/output/`.

Enforce storage and transfer limits. Inspect untrusted files inside
isolation. Reject paths that escape the allowed directory, symlinks and
special files. Preserve CSV and spreadsheet formula protections. If the
required isolation is unavailable, leave file access disabled.

Before implementation, decide which formats and limits to support and how
to handle concurrent writes.

## Example of a download in a later turn

1. The user asks for totals by product. The model calls `run_python` to
   read the two uploads and write `/output/totalen.csv`.
2. OmniChat saves the validated file before returning success to the model.
   The assistant replies “Done!”
3. The user reopens the chat and asks for the link. In **None**, the model
   sees the conversation text without the earlier program or tool result.
   It can run `ls -l /output/` to find the file. If several files look
   plausible, it can inspect them or ask the user.
4. The model writes the following reply.

   ```markdown
   [Download the totals](attachment:/output/totalen.csv)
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
| `exited` with any exit code from 0 to 255 | Save the changes if validation and quota checks pass. |
| `stopped` due to cancellation, timeout or output limit | Discard the changes. |
| Sandbox failure, including a memory kill | Discard the changes. |
| File validation or quota check fails | Discard the changes. |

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
