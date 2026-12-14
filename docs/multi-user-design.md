# Chat ownership and artifacts in OmniChat

Status: proposed

Two guests should be able to create a file with the same name at the same
time. Each should see only their own result, even after reopening the chat.
The [sandbox design](sandbox-run-python-design.md) isolates execution.
OmniChat owns access, persistence and capacity limits.

The [attachment design](attachments-design.md) maps these rules onto the
chat's file catalog, upload handling and turn links.

## Public and local access

The public hostname and the local URL currently reach the same OmniChat
process. The server checks ownership and decides which features each request
can use. `?dev` requests diagnostics for a turn. The server grants access
to the full trace only on the configured local listener.

| Entry point | Current behavior |
| --- | --- |
| `chat.omniscripta.com` | Guest chat history, selection of loaded models and live voice when configured. |
| `chat.omniscripta.com/?dev` | The same public features and storage. Full model traces stay local. |
| `127.0.0.1:8016` | The public chat features plus `run_python`, CSV input and output, and model loading when configured. |
| `127.0.0.1:8016/?dev` | The same local features, with the llm-pool request and response for new text turns visible in the UI. |

Public chat history stores messages, replies and tool activity in SQLite.
Live voice has a separate storage path. OmniChat sends WAV chunks to
asr-pool, which writes them to its work directory. Check both paths when
deciding what public use may leave on disk. A voice turn can write audio
even when the composer offers no file uploads.
[Chat storage](../app/conversation/store.py) · [Voice client](../app/upstreams/asr_pool.py)

### Options for later

A first change could keep public chat history and keep upload and artifact
storage local. The decisions below are open.

- Set an automatic retention period for public chat history. Account for
  backups when deciding how long content actually remains. Any retained
  conversation can contain unwanted text.
- Check when asr-pool deletes raw audio after success, cancellation, failure
  and restart. Keep the transcript with the chat if desired. Reclaim audio
  as soon as processing no longer needs it.
- If friends need more tools, use an invite-only entry point. Decide which
  features and storage paths the invited group can use.
  [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/access-controls/policies/)
- If public access needs stronger isolation, run a separate public instance
  with only its own storage and credentials. A text demo with temporary
  history is an option if durable public content is out of scope. In that case,
  verify the full path, including proxy buffering, logs, swap and upstream
  services. A runner VM covers tool execution only.

## What belongs to whom

| Record | Scope |
| --- | --- |
| Guest | The existing server-side owner resolved from the guest cookie. Tabs in the same browser profile share it. The cookie is not an account or a reliable identity for abuse prevention. |
| Chat | One owner. A chat ID is not a credential. The server checks ownership on each request. |
| Attachment or artifact | One chat. An artifact also points to the turn that created it. The display name is not a storage key. |
| Run | One tool call. Its temporary files and processes are not part of the chat record. |

```mermaid
flowchart TB
    G1["Guest A"] --> C1["Chat 1"]
    G1 --> C2["Chat 2"]
    G2["Guest B"] --> C3["Chat 3"]
    C1 --> F1["result.csv<br/>File ID A"]
    C3 --> F2["result.csv<br/>File ID B"]
```

Two files can have the same display name without colliding. Guest A can use
File A in Chat 1, but not in Chat 2. Guest B cannot access it in any chat.

Keep the existing owner check. Resolve each requested input or artifact against
the current chat, even when the owner has access to both chats. Return not found
for an unknown ID or a file outside that chat. Apply the same check to downloads
and to files selected as inputs. Never accept a server path from the browser
or the model.

The user explicitly selects the files for a turn. OmniChat passes only those
files to the runner. Opening a chat or naming a file in a prompt does not attach
anything. Start with one CSV attachment or one selected CSV artifact from the
same chat. No transfer or shared library across chats in v1.
Recheck the chat and selected input at dispatch. A deleted chat or missing
file cannot start a run. Hold the chat's active-reply slot through publication.

## Save the result, discard the workspace

Store bytes durably under a final, server-generated ID before committing the
artifact and its originating turn in one SQLite transaction. No file moves
after commit. A later successful run replaces staged output with the same
display name in that reply. Different names stay separate. A failed run or
one without files changes nothing. The UI builds download links from committed
records, not model text. Serve CSV as an attachment, with MIME sniffing and
caching disabled.

Do not publish files from failed or cancelled runs. If a reply stops before the
artifact is committed with its turn, discard the staged file. If the commit
succeeds before the browser disconnects, reopening the turn shows the file.
On chat deletion, collect file IDs and delete their records in the same
transaction. Remove the bytes after commit. Keep the existing busy-chat rule
and apply it to file writes as well. Sweep stale staging and unreferenced
blobs before serving requests at startup, not during active uploads.

## Storage and expiry

Cap both CSV uploads and generated files by size and count per file, owner
and instance, as applicable. Reserve space before keeping bytes and enforce
the bound while streaming, also without a declared length. Include in-flight
uploads and staged outputs. Release reservations on failure. Report rejected
output in the tool result so the model does not promise a download.

Expire files when the guest record expires or after 30 days of chat
inactivity. Use the same metadata-first removal as explicit deletion. Skip
active replies and file transfers. This does not erase the transcript or
turn a private chat back into a public-web chat. These bounds and expiry cover
the new CSV workflow. They do not change existing MP3 attachment retention.

## Concurrent use

Keep one active reply per chat in the current single-process server. Separate
chats can still chat while Python is busy. OmniChat allows one active Python
run per owner. The runner allows two in total. Both reserve capacity before
launch, including calls from the same model batch. If capacity is full,
return a busy result without queueing across replies. Within a reply, run a
batch's Python calls in order. Release slots only after teardown. An overdue
runner must not keep the chat busy while the runner reconciles its slots.
A new cookie does not reset instance limits.

## Acceptance tests

1. Use two browser profiles. Run both at once with different input and the
   same output name, `result.csv`. Each sees its own bytes. Reopen after an app
   restart and repeat the download. Neither can download or feed the other's
   artifact into a run, even with its ID.
2. Try the same access between two chats of one owner. A second tab in one
   chat cannot start a second reply. A second chat can still send text while
   the owner's Python slot is occupied. Excess runs do not start.
3. Cancel one user's run while the other's is active. Only the cancelled run
   is torn down. It leaves no download, and the slot becomes available. In
   one reply, create `result.csv`, then successfully compute a statistic
   without writing a file. The download still contains the original bytes.
   A later successful run writing `result.csv` replaces its bytes but keeps
   other names. A failed retry changes nothing.
4. Crash before and after the publication commit. Before it there is no
   download and startup reclaims the bytes. After it the download works.
   Delete a chat before dispatch and verify no run starts. Delete after
   publication and verify the link stops working and bytes are reclaimed.
5. Exceed upload or output quotas with in-flight requests. Check that excess
   bytes are not retained, and that chat inactivity and guest expiry free
   capacity without sweeping another request's active files.
