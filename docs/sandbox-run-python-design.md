# Sandbox and run_python in OmniChat

Status: proposed

Give OmniChat a Python tool for calculations and small file tasks without giving
model code access to the host. Prove the runner first, then move OmniChat's
existing audio probe into isolation before enabling Python.

## Execution boundary

Treat model code, tool arguments and uploads as untrusted, even when the
executable and its options are fixed.

```mermaid
flowchart TB
    P["Self-hosted llm-pool"]
    A["OmniChat<br/>Checks chat and file access"]
    R["Runner<br/>Separate account, fixed profiles"]
    S["One fresh gVisor sandbox per run<br/>No network or access to app storage"]

    A -->|"Private chat context, no web tools"| P
    P -->|"Model reply or tool call"| A
    A -->|"Run ID, code and approved bytes"| R
    R -->|"Status and validated output bytes"| A
    R -->|"Launch with read-only inputs"| S
    S -->|"Collect bounded output after teardown"| R
```

The diagram shows a Python call in a private file chat. Only OmniChat talks
to the model pool and opens app files. The sandbox sees copies of approved
inputs, not their storage paths.

- Use separate app and runner users. Restrict a local Unix socket to those
  users and check the caller. The app cannot read runner staging or access
  the runtime socket. The runner cannot read app storage or secrets.
- Use a pinned image and a fresh gVisor sandbox per call. Select gVisor
  explicitly on every launch and verify the actual runtime through the
  trusted launcher before starting the workload. Never rely on the engine
  default or a workload's report. If verification fails, refuse the run.
  No ordinary container or host fallback.
- Use a read-only root and inputs, bounded writable scratch and output, no
  network, no host services, no GPU, no capabilities, and a non-root workload.
  Do not mount app files or a workspace shared across calls. Use gVisor without
  granting the runner host-root authority. Record the privileges used on dc2.
  [gVisor security model](https://gvisor.dev/docs/architecture_guide/security/)
- Enforce CPU, memory, process, disk, input, output and wall-clock limits
  outside the workload. Bound output as it is read, including runtime logs.
  Stop the whole sandbox on timeout or disconnect. At runner startup, clean
  up its orphaned sandboxes and staging before accepting work.

## App-to-runner protocol

The app streams approved file bytes, not paths. Use a strict, bounded request
with an app-generated run ID, a bounded admission deadline, a fixed profile,
script bytes for Python only, and input bytes under validated flat names.
The runner owns executables, arguments, images and mounts.
Reject unknown fields or profiles, path-like or duplicate names, and over-limit
streams. Set separate bounds for Python and MP3, with no more than the existing
128 MiB upload cap for MP3. The response carries status, bounded stdout and
stderr, and approved output bytes with display metadata. Neither direction
accepts host paths. File ownership remains an app check.

The text-only pilot drops stderr and returns only bounded plain stdout on
success. Its pinned image includes built-ins and `math`, not a full Python
standard library.

For one CSV output, the app builds a fixed Python program from validated
text cells and reads the CSV from bounded stdout. The tool arguments carry
the display name. Run the existing CSV inspector in a fresh sandbox before
committing the output with its turn.

On the same authenticated socket, a bounded status query checks one run ID.
The runner reports a run settled only when its work has stopped and it cannot
start later. Count admitted work from reservation through teardown. Deny
late or duplicate submissions. After a runner restart, withhold settled
status until orphan cleanup is complete.

This status contract applies to Python. MP3 inspection replies on its
original connection after cleanup. It rejects duplicate pending IDs
and does not retain settled IDs.

Only collect files after the sandbox and its processes stop. Accept bounded
regular files from the designated output directory. Reject symlinks, hard
links, special files and nested paths. Validate CSV bytes with a fixed parser
in a fresh sandbox. Require nonempty UTF-8, consistent columns and bounded
rows and fields. In the app, accept flat display names with up to 64 ASCII
letters, digits, hyphens or underscores before `.csv`. Reject duplicates
within a run. Use separate storage IDs and no browser preview. The
[ownership design](multi-user-design.md) covers publication and access.

## Tool contract

Python is off unless explicitly enabled and its runner profile is ready. Test
on a loopback-only instance reached through an authenticated SSH tunnel, not
through the public guest site. In text chat, `run_python` accepts only a bounded
`code` string and uses standard Python. Return status and bounded output through
`Completed`. Status and file metadata cannot come from stdout. Do not put
code, raw output or host paths in operational logs.

Give Python two attempts per reply, independent of search. Count attempts
before dispatch. Within a batch, the Python handler runs its calls one at a
time in call order under one owner slot. Separate tool handlers can still run
in parallel. Return a result for each call ID, including attempts refused for
budget or time. Keep validated outputs per display name within the reply.
A later successful run can replace a matching name. Other names stay.
A failed run or a successful run without files leaves the staged set intact.

Bound the app's connect, execution and teardown waits by the tool deadline.
If the runner stalls, close the connection and return failure in time for the
final answer. The runner treats disconnect as cancellation and independently
enforces its own deadline. Do not release capacity on an unconfirmed stop or
offer the affected profile again until a status query confirms that the run
is settled. Retry the bounded check before a later reply so recovery needs no
app restart. A stalled runner must not keep the chat busy.

Define receipt retention before enabling model-generated Python. The fixed
probe's lifetime cap is not suitable for regular use. Retain receipts
through the admission and reconciliation windows. An expired or unknown
receipt must not release an unresolved slot.

## Keep private file data inside OmniChat

Enable CSV inputs and artifacts only in text chats on the configured local
listener. Set private mode on the chat row when saving its first CSV and
never clear it. Check the persisted mode before running a reply or restoring
history. Private chats offer only the active file tool. Once the runner
verifies a generated CSV, close tool access for the remaining rounds of that
reply. Every inference request uses the existing `allow_remote: false` flag.
The self-hosted pool
checks the resolved backend when admitting the request and rejects its
remote backends. Point OmniChat at this trusted pool.

Refuse voice connections and other file tools on the server for private
chats. Any future branch, memory or export workflow must preserve the
boundary or refuse private chat data.

The chat owner can view llm-pool requests and responses with `?dev` on the
direct local listener. The trace is sent with the reply and omitted from
saved chat history.

Render model-written links and images as inert text in private chats. Only
verified artifact records can produce clickable file downloads there.

## Existing MP3 path

Where MP3 uploads are enabled, the [upload probe](sandbox-mp3-inspection.md)
runs `ffprobe` in gVisor with a 128 MiB upload cap and a two-hour duration
limit. That probe does not isolate the full transcription path.
[Job submission](../app/upstreams/asr_worker.py) still sends the original MP3
to the worker queue. The Python pilot and instances with a public origin keep
transcription disabled. Isolate the worker's decoding before widening access
or moving audio into the [attachment catalog](attachments-design.md).

## Phases and gates

1. **Prove the runner.** Unregister gVisor in the test runtime and verify that
   neither profile starts, even if an ordinary runtime is the default.
   Confirm gVisor from the launcher and a fixed script inside. Test socket
   access, account permissions, invalid protocol messages, mount isolation,
   rights and network isolation (IPv4, IPv6 and DNS). Run two sandboxes with
   distinct fixture data. Exercise limits, teardown, restart cleanup and
   rejection of unsafe output. Record the verified settings before integration.
2. **Move OmniChat's MP3 probe.** Pin the current success, malformed and too-long
   MP3 results with fixtures. Check inspection failure and timeout return 503.
   The offline profile preserves these results and removes the host path.
   Give MP3 inspection its own bounded capacity within the host resource
   budget. With both Python slots busy, an MP3 can still be inspected. If
   inspection capacity is full, return a retryable 503.
3. **Enable text-only Python.** With the runner absent or not ready, no pool
   request offers Python. A fake stalled runner does not block the final answer.
   The next reply omits Python until status confirms teardown, then the tool
   returns without an app restart. Test that a delayed request cannot start
   after reconciliation. Two Python calls in one batch yield ordered results
   with at most one active sandbox for that owner. Close a text stream and
   verify teardown without stopping another owner's run.
4. **Enable CSV.** Run the multi-user tests. Inspect actual pool payloads and
   admissions for private chats, including on restart and during model changes.
   Reject remote backends, voice and incompatible tools. Test Markdown links,
   bare URLs and images for inert rendering. Check that invalid CSV or unsafe
   names cannot surface as files. Only committed records become downloads.

Separately, run opt-in Gemma and Qwen evals for Python routing and search
grounding with Python offered. These measure model behavior, not isolation.

Out of scope are `fetch_url`, media conversion, Office and PDF parsing, extra
Python packages, inline previews, persistent kernels, upstream decoder
isolation and public rollout.
