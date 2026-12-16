# Files in an OmniChat conversation

Status — proposed

A chat remembers the files uploaded to it and the outputs it produced.
Start a chat with **New** in the sidebar. Use **+** in the composer to pick a
file. The file appears in a removable chip and uploads when you send the
message. Files appear as downloads under the associated messages, including
after reopening the chat. A later sidebar can show **Uploads** and **Outputs**
from the same records.

The [ownership design](multi-user-design.md) defines who can use a file and
when it expires. This document defines where file handling lives and how
uploads and outputs reach the chat. The first format in the file catalog is
CSV. The same chat keeps its messages, tools and model selector when a CSV
is added. The guest cookie controls access to the chat.

## What the chat remembers

| Record | What it stores |
| --- | --- |
| `files` | Server-generated file ID, chat ID, upload or output, display name, verified format, byte count and creation time. An output also records the turn that created it. |
| `turn_files` | Chat ID, turn ID and selected file ID. A file can be selected again in the same chat without copying it. |
| File bytes | Private disk storage under the file ID, outside static assets. The display name is never part of a storage path. |

An accepted upload appears in the chat's file list even before it is used.
Removing a file from the composer only clears its selection for that message.
When a chat reopens, put the newest upload without a saved message back
in the attachment chip. Sending it again uses the existing file.
Save a turn and its input links in the same SQLite transaction. Reject links
to files from another chat, even if both chats belong to the same guest.
Resolve IDs and check ownership on upload, list, selection and download.
Recheck selected inputs before handing them to a tool.

Give `turns` and `files` unique keys on `(chat_id, id)`. Use composite foreign
keys from `turn_files` to both tables. An output must also reference its
originating turn in the same chat with `(chat_id, origin_turn_id)`. An
upload has no originating turn. A SQLite `CHECK` enforces which kind needs
a turn, even when the foreign key is `NULL`. A file deletion cascades to its
`turn_files` links. Reopening an old turn after its file expires shows the
original text without the file link.

Use `/api/conversations/{chat_id}/files` for the metadata list and uploads.
The server validates each upload before publishing it. The
`/{file_id}/download` subroute serves bytes. A new message sends the selected
IDs as `file_ids`. None of these calls accepts a path.

## How files reach the list

```mermaid
flowchart LR
    U["Upload"] --> S["Bounded staging"]
    O["Output from a successful tool run"] --> S
    S --> I["Inspect in the sandbox"]
    I -->|"Accepted"| F["Chat file record and stored bytes"]
    I -->|"Rejected"| R["Discard staging"]
    F --> L["List or download"]
    F -->|"User selects for a turn"| T["Sandboxed tool gets that input"]
```

OmniChat stages bytes and enforces size and capacity limits while streaming.
An extension can choose the inspection profile but does not prove the format.
The [runner](sandbox-run-python-design.md) parses untrusted bytes in its
isolated profile. OmniChat never parses the file on the host as a fallback.
If the profile is unavailable, the upload cannot become an accepted file.

Keep only the upload's base name. Reject empty names, `.`, `..`, control
characters, bidirectional formatting characters and names over 128
characters. Render names as text. Bind the selected file ID to the tool on
the server. Encode download names as UTF-8 in `Content-Disposition: filename*`.
Output names keep the sandbox design's stricter rule.

`fsync` the validated staged file, rename it to its private final path on
the same filesystem, then `fsync` the destination directory. Commit SQLite
metadata only after those steps succeed. For outputs, wait until the
sandbox settles and commit the file records with the originating turn.
Failed or cancelled runs publish nothing from that run. A crash before
commit can leave an orphan, but not a visible download.

The browser builds download links from file records. Serve files as
attachments, with content sniffing and caching disabled. Open stored bytes
without following links. Serve only a regular file whose size matches the
record. Return not found otherwise. A tool gets the selected file. The CSV
pilot can use the chat's sole CSV upload for follow-ups. CSV uploads,
downloads and tools require the direct local listener. The selected model
receives the relevant tool results. With DeepSeek selected, those results
go to the DeepSeek API. The DeepSeek Search API receives the model-written
query, which can include text from the chat or a CSV result.

In chats with CSV files, display model-written Markdown links, bare URLs
and image labels as plain text. File downloads and the source links from
web search remain clickable. The server checks for CSV files before each
reply so an upload in another tab takes effect immediately.

## Cleanup and expiry

Create the catalog and private storage even if uploads, Python and
transcription are disabled. Cleanup never needs the runner or worker.
Collect the file IDs and remove access in one SQLite transaction, then
reclaim their bytes. Refuse deletion during an active reply or write.
Future upload and publication writers must release any busy registration
in `finally`, including on cancellation. Downloads do not hold that guard.
An already-open descriptor stays readable after unlink. Close it in
`finally`, including on disconnect.

Derive the file root and its lock from the resolved SQLite path. Hold an
exclusive `flock` for the app process's lifetime. Refuse to start a second
process on the same store. Only the lock holder sweeps stale staging and
unreferenced files before serving requests.

Before enabling real uploads, add expiry at startup and once per hour.
Expire files when their guest expires or after 30 days of chat inactivity.
Skip busy chats and try again on a later pass. Expiry runs even when file
creation is switched off. It leaves the transcript and chat mode intact.

## Backend boundaries

```text
app/
  attachments/
    service.py          Upload, selection, listing and deletion rules
    storage.py          Stage, publish and remove private bytes
    inspection.py       Select an allowed format and sandbox profile
  conversation/
    store.py            Chat, file and turn records in SQLite
    transcription.py    Audio job orchestration and progress
  upstreams/
    runner/
      client.py         Send requests and receive replies
      ipc.py            Authenticate peers and frame messages
runner/                 Isolated inspection and execution profiles
```

Keep CSV limits and user-facing rejection messages in
`attachments/inspection.py`. The upstream client transports bytes under
the supplied protocol bounds. The runner profile enforces its own hard
limits and parses the file. Existing MP3 and Python client policy stays
where it is until separate work moves it. Routes call the attachment
service. The tool loop stays file-agnostic.

## Implementation and tests

1. **Catalog and storage.** Add the records, locked private storage, and
   list and download routes. Use trusted fixtures to test restart, same-name
   files, cross-chat links and outputs without a turn rejected by SQLite.
   Test deletion with processing off and after a cancelled download, a
   crash on either side of commit, a truncated file, and a second process
   trying to open the store.
   Do not expose an upload route yet.
2. **One CSV input.** Run the fixed CSV inspector inside the offline Python
   guest. It reads UTF-8 comma-separated CSV and returns record and column
   counts. The first record may be a header. Each file can be up to 1 MiB.
   The limits are 10 files per guest and 128 per instance. The instance
   accepts one upload at a time.
   Verify local admission, runner availability, streamed size limits,
   unsafe names, expiry during a write or download, and reuse after restart.
3. **One CSV output.** In a local text chat, `create_csv` takes a filename
   and rows of text cells. A fixed Python script writes up to 4 KiB of CSV.
   A fresh sandbox verifies the result. Save it with the originating turn
   and show its download under the reply. Count it against the same quotas
   as uploads. Test cancellation, failed commits, reopening the reply and
   refusing access from a different chat.
4. **Later.** Build the sidebar from the catalog. Keep the existing MP3
   records and transcription jobs separate until end-to-end decoding is
   isolated and migration is designed. Add other formats one at a time.

No accounts, cross-chat file library, previews or automatic retrieval in
this design. The existing MP3 workflow is not enabled or migrated here.

Generated CSV cells use printable text, ordinary spaces, tabs and line
breaks. After trimming leading whitespace and normalizing Unicode for the
check, `=`, `+`, `-` and `@` are refused at the start of a cell. Signed
numbers with at most one decimal point or comma are allowed. The tool
reports rejected cells without rewriting their values. The model can fix
one invalid call before spending its single generation attempt.

## Local activation

1. Include `runner/profiles/csv.py` in `launcher.pyz` and verify the updated
   launcher with gVisor. Keep the local listener and runner account
   restrictions in place.
2. Before enabling uploads, stop OmniChat and back up the SQLite database
   together with its `.files` directory. Keep both in the pre-pilot backup.
3. Start the local instance with `OMNICHAT_RUN_PYTHON=1` and
   `OMNICHAT_CSV_ATTACHMENTS=1` to enable CSV creation. For uploads, also
   enable `OMNICHAT_PYTHON_CSV=1` with a launcher that accepts `python-csv`.

## Python with a CSV attachment

The app offers `run_python` for the explicitly selected file or the
chat's sole CSV upload. The fixed inspector validates uploads and generated
CSVs inside the runner. With several uploads the app requires an
explicit selection. The app checks chat ownership again when opening the file.
On a follow-up that uses the sole upload, `create_csv` is also available.
Both tools take turns on the launcher. When the Python call succeeds, the
saved turn links to the CSV it received.

The runner takes one stream of up to 1 MiB and mounts it read-only at
`/input.csv` in the existing offline Python sandbox. The model supplies
only `code` and can use `_csv.reader` in the minimal Python image. The
normal time and stdout limits apply. The model sees stdout in the current
reply. The chat saves the visible reply and tool status.

This pilot covers reading CSVs and returning text on the direct local
text route. Writing files from Python and
supporting other input formats need their own design. To test CSV input, ask
a model to read a specific cell and filter several rows. Reopen the chat and
repeat a question using the original upload.

For rollback, unset `OMNICHAT_PYTHON_CSV` and restart the app before
reinstalling an older launcher.
