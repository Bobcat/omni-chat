# Sandbox and run_python in OmniChat

Status: proposed

Give OmniChat a Python tool for calculations and small file tasks without giving
model code access to the host. Prove the runner on its own first. Use it to
isolate the existing audio upload check before enabling a new executing tool.

## Execution boundary

Treat model code, tool arguments and uploaded files as untrusted. A fixed
command is not exempt. OmniChat currently calls `ffprobe` on uploaded MP3s
[outside a sandbox](../app/conversation/transcription.py). The file protocol
restriction and timeout are useful, but they do not isolate the parser.

- Use a separate runner account and a local Unix socket restricted to the app
  and runner. The app does not get the container runtime socket. Use fixed
  runner profiles for Python and MP3 inspection. The model cannot specify an
  image, executable on the host, mount, environment variable or runtime flag.
- Verify gVisor on dc2 before wiring the runner into OmniChat. Use a fresh
  sandbox for each call with a pinned image, read-only root and no network,
  secrets, GPU or host services. Drop capabilities and run the workload as a
  non-root user. Keep private staging separate from the app's files.
- Pass only the script and approved read-only inputs. Use bounded writable
  scratch and output space. Do not mount the project, chat database, home
  directory or a workspace shared across calls. No installer or runtime
  package downloads.
- Enforce CPU, memory, process, disk, output-byte and wall-clock limits outside
  the workload. Bound output as it is read, including runtime logs. Stop the
  full sandbox on timeout or cancellation, then clean up its staging. The
  runner must also clean up if the client or runner restarts.
- If isolation is missing or fails a check, do not start the operation. Do not
  fall back to an ordinary container or host subprocess. gVisor reduces host
  exposure but does not replace limits, network policy or host patching.
  [gVisor security model](https://gvisor.dev/docs/architecture_guide/security/)

Only collect files after the sandbox and its processes stop. Accept bounded
regular files from the designated output directory. Reject symlinks, hard
links and special files. Use server-owned storage IDs and safe display names.
In v1 accept CSV downloads only, with no browser preview. The
[ownership design](multi-user-design.md) covers publication and later access.

## Tool contract

In the first chat integration, `run_python` accepts only a bounded `code`
string and uses standard Python. Offer it in text chat on the access-controlled
test instance. Return a short structured status, exit reason and bounded
stdout and stderr through the existing `Completed` tool result. The runner
reports status and file metadata separately from untrusted program output.
Do not include host paths or put code and raw output in operational logs.

Give Python a budget independent of search. Start with two attempts per reply.
Count each attempt before dispatch, including one refused as busy. The loop
runs a batch concurrently. Respect the earlier of the runner's time limit
and the tool deadline so the model still has time to answer. Stop the sandbox
when the user stops the reply or the stream disconnects. Keep the loop generic.

## Keep private file data inside OmniChat

Network isolation of the runner does not stop the model from putting private
output in a web query or sending it to a hosted model. In the file phase,
enable uploads and artifacts only in explicitly enabled private text chats.
Persist that chat mode before accepting files. Every turn in these chats uses
verified local inference, with no hosted fallback or web tools. This includes
follow-ups that might carry file-derived text in history. If a local profile
cannot be verified, do not send the request. Do not offer voice or other file
tools in these chats until they enforce the same rule.

## Phases and checks

1. **Prove the runner without OmniChat.** Use fixed test scripts. Verify that
   input is read-only and no run sees another run's files, app secrets or host
   services. Check no network access, including DNS and IPv6. Exercise each
   resource limit, interrupted clients, teardown and orphan cleanup. Record
   verified runtime settings and limits before connecting the app.
2. **Move MP3 inspection.** Run the same `ffprobe` duration check in a fixed,
   offline sandbox profile. Verify valid, malformed and oversized uploads and
   cancellation. If the profile is unavailable, report inspection unavailable.
   Remove the direct host path. Leave transcription job handling unchanged.
3. **Enable text-only Python in the test instance.** Verify that an unavailable
   runner never starts host code, parallel calls cannot exceed budget, and
   cancelling one run leaves the other alone. Run opt-in Gemma and Qwen evals
   for when to use Python and when not to. Rerun search grounding with Python
   offered, including prompts that should not search.
4. **Add one CSV workflow.** Attach a CSV, produce a new CSV and download it
   after reopening. Run the multi-user tests. Check that file text and earlier
   file-derived replies cannot leave via hosted inference or search. Test
   link and oversized outputs. Show download links only for committed files.

Out of scope are `fetch_url`, media conversion, Office and PDF parsing, extra
Python packages, inline previews, persistent kernels and public rollout.
MP3 inspection is a migration of existing behavior, not a new media tool.
