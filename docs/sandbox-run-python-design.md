# Sandbox and run_python in OmniChat

Status: proposed

Give OmniChat a Python tool for calculations and small file tasks without giving
model code access to the host. Prove the runner first, then move OmniChat's
existing audio probe into isolation before enabling Python.

## Execution boundary

Treat model code, tool arguments and uploads as untrusted, even when the
executable and its options are fixed.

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
with a fixed profile, script bytes for Python only, and input bytes under
validated flat names. The runner owns executables, arguments, images and mounts.
Reject unknown fields or profiles, path-like or duplicate names, and over-limit
streams. Set separate bounds for Python and MP3, with no more than the existing
128 MiB upload cap for MP3. The response carries status, bounded stdout and
stderr, and approved output bytes with display metadata. Neither direction
accepts host paths. File ownership remains an app check.

Only collect files after the sandbox and its processes stop. Accept bounded
regular files from the designated output directory. Reject symlinks, hard
links, special files and nested paths. Accept CSV downloads only, with no
browser preview. The app assigns storage IDs. The
[ownership design](multi-user-design.md) covers publication and later access.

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
budget or time. Retain only the last successful run's validated outputs for
that reply. A failed retry does not replace them.

Bound the app's connect, execution and teardown waits by the tool deadline.
If the runner stalls, close the connection and return failure in time for the
final answer. The runner treats disconnect as cancellation and independently
enforces its own deadline. Do not release capacity on an unconfirmed stop or
offer the affected profile again until the runner reconciles the run. A
stalled runner must not keep the chat busy.

## Keep private file data inside OmniChat

Set private mode on the chat row at creation and never clear it. Enable CSV
inputs and artifacts only in these text chats. Check the persisted mode when
building **every** model request, including later rounds, retries and restored
history. Do not add web tools or their instructions. Keep `allow_remote: false`
and require the self-hosted pool to admit only positively identified local
backends for these requests. Check the actual route at admission, not a
model label or an earlier admin lookup. Unknown routes are denied. Refuse
voice connections and other file tools on the server for private chats.
Any future branch, memory or export workflow must preserve the boundary
or refuse private chat data.

Render model-written links and images as inert text in private chats. Only
verified artifact records can produce clickable file downloads there.

## Existing MP3 path

OmniChat's [upload probe](../app/conversation/transcription.py) runs `ffprobe`
on the host now. [Job submission](../app/upstreams/asr_worker.py) also copies the
original MP3 into the worker queue. The worker and ASR backend may inspect or
decode those bytes. Their active parsers and isolation are not verified.
Moving the upload probe does not isolate the end-to-end transcription path.
Trace the active worker and pool on the test instance before calling MP3
handling isolated. Document each parser and its boundary. If the original
MP3 is decoded outside isolation, fix that in separate work before expanding
audio exposure. Do not change transcription job handling in this PR.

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
3. **Enable text-only Python.** A fake stalled runner must not block a final
   answer or admit another run before reconciliation. Two Python calls in one
   batch yield ordered results with at most one active sandbox for that owner.
   Close a text stream and verify teardown without stopping another owner's run.
4. **Enable CSV.** Run the multi-user tests. Inspect actual pool payloads and
   admissions for private chats, including on restart and during model changes.
   Reject unknown backends, voice and incompatible tools. Confirm that rendered
   model links are inert and downloads come only from committed records.

Separately, run opt-in Gemma and Qwen evals for Python routing and search
grounding with Python offered. These measure model behavior, not isolation.

Out of scope are `fetch_url`, media conversion, Office and PDF parsing, extra
Python packages, inline previews, persistent kernels, upstream decoder
isolation and public rollout.
