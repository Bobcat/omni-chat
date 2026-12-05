# Chat ownership and artifacts in OmniChat

Status: proposed

Two guests should be able to create a file with the same name at the same
time. Each should see only their own result, even after reopening the chat.
The [sandbox design](sandbox-run-python-design.md) isolates execution.
OmniChat owns access, persistence and capacity limits.

## What belongs to whom

| Record | Scope |
| --- | --- |
| Guest | The existing server-side owner resolved from the guest cookie. Tabs in the same browser profile share it. The cookie is not an account or a reliable identity for abuse prevention. |
| Chat | One owner. A chat ID is not a credential. The server checks ownership on each request. |
| Attachment or artifact | One chat. An artifact also points to the turn that created it. The display name is not a storage key. |
| Run | One tool call. Its temporary files and processes are not part of the chat record. |

Keep the existing owner check. Resolve each requested input or artifact against
the current chat, even when the owner has access to both chats. Return not found
for an unknown ID or a file outside that chat. Apply the same check to downloads
and to files selected as inputs. Never accept a server path from the browser
or the model.

The user explicitly selects the files for a turn. OmniChat passes only those
files to the runner. Opening a chat or naming a file in a prompt does not attach
anything. Start with one CSV attachment or one selected CSV artifact from the
same chat. No transfer or shared library across chats in v1.

## Save the result, discard the workspace

Store artifact metadata in SQLite and the bytes in private application storage
under a server-generated ID. Stage validated output before the reply finishes.
Publish the artifact record with its originating turn in the same database
transaction. The UI builds the download link from that record, not from model
text. Serve CSV as an attachment, with MIME sniffing and caching disabled.

Do not publish files from failed or cancelled runs. If a reply stops before the
artifact is committed with its turn, discard the staged file. If the commit
succeeds before the browser disconnects, reopening the turn shows the file.
On chat deletion, revoke access with the database records first and then remove
the bytes. Reclaim stale staging files or unreferenced blobs after crashes.
Do not reclaim files still in use by an active turn.

## Concurrent use

Keep one active reply per chat in the current single-process server. Separate
chats can still chat while Python is busy. OmniChat allows one active Python
run per owner. The runner allows two in total. Both reserve capacity before
launch, including calls from the same model batch. If capacity is full,
return a busy result without queueing. Release slots only after teardown.

Keep the current busy-chat rule for deletion. Check that the chat still exists
for that owner when publishing output. Bound retained artifact bytes and count
per owner and in total. Set the limits before enabling the file workflow.
A new guest cookie must not reset the total capacity or storage bounds.
For v1 use an access-controlled test instance, not the public anonymous site.

## Acceptance tests

1. Use two browser profiles. Run both at once with different input and the
   same output name, `result.csv`. Each sees its own bytes. Reopen after an app
   restart and repeat the download. Neither can download or feed the other's
   artifact into a run, even with its ID.
2. Try the same access between two chats of one owner. A second tab in one
   chat cannot start a second reply. A second chat can still send text while
   the owner's Python slot is occupied. Excess runs do not start.
3. Cancel one user's run while the other's is active. Only the cancelled run
   is torn down. It leaves no download, and the slot becomes available. Check
   a disconnect at publication time and confirm that a staged file never
   appears as a download without its recorded turn.
4. Delete a chat after a completed run. The old download no longer works and
   the bytes are reclaimed. Force one publication or cleanup failure and
   check that restart cleanup removes only unreferenced files.
