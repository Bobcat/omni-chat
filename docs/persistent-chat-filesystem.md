# A persistent filesystem per chat

This proposal is independent of the
[model context and tools plan](model-context-and-tools.md).

A user asks for a CSV. Python writes `/output/totalen.csv` and the assistant
answers “Done!” The user can ask for the download link in the next turn.
The file is still there after reopening the chat, even in **None**.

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

Explain the directories and the link syntax once in the base instructions
for chats with file access.

```text
/input/   Read-only uploads for this chat.
/output/  Read and write files here to keep them across calls and turns.
/tmp/     Cleared after each tool call.

To offer a download, write [Download](attachment:/output/filename).
```

List only the uploads that arrived with the current message. For example,
the turn that introduces two files gets this additional context.

```text
New uploads:
- /input/januari.csv
- /input/februari.csv
```

The model can inspect the directories itself. The harness never picks a
file, ranks candidates or adds a download link. A new upload during a tool
call becomes available to the next call. The running call keeps its original
view. Steering needs no new directory or turn number.

## A download after “Done!”

1. The user asks for totals by product. The model calls `run_python` to
   read the two uploads and write `/output/totalen.csv`.
2. OmniChat saves the validated file before returning success to the model.
   The assistant replies “Done!”
3. The user asks for the link. In **None**, the model sees the conversation
   text without the earlier program or tool result. It can run
   `ls -l /output/` to find the file.
4. The model writes the following reply.

   ```markdown
   [Download the totals](attachment:/output/totalen.csv)
   ```

The browser recognizes download links under `attachment:/output/` only.
The server checks chat ownership and resolves the path inside that chat
on every download. If several files look plausible, the model can inspect
them or ask the user. It can also open the saved CSV to add a column.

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

OmniChat owns the files. Keep file access on the direct local listener and
check chat ownership before every transfer. Start with local models only.
Giving a remote model access to these paths can expose names and contents,
even with tool history set to None.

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

Before implementation, decide which formats and limits to support, how
to handle concurrent writes and whether to allow remote models to access
chat files.
