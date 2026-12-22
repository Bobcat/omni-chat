# A persistent filesystem per chat

**The harness provides an empty directory structure and otherwise leaves
file management to the user and the model.** It carries out their file
operations, persists changes and enforces access, isolation and storage
limits. Add further behavior only when a concrete problem justifies it.

Each chat has one filesystem. All models available in that chat use the
same paths, permissions, upload notices and download syntax. Switching
models preserves the files.

The persistent directories are independent of messages, turns, tool calls
and the selected [history mode](model-context-and-tools.md). Only `/tmp/`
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
Keep permanent storage outside the sandbox. On success, apply validated
changes under `/output/`, including renames and deletions. A failed or
cancelled call leaves the previous files intact.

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
