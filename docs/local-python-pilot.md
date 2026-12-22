# Local sandbox tools

OmniChat sends Python and Bash programs to a separately installed
[Sandbox Pool](https://github.com/Bobcat/sandbox-pool) over an authenticated
Unix socket. OmniChat uses the guest's server-side ID as the scheduling key.
The pool verifies the app's account and runs each job in a fresh gVisor sandbox.

The Python profile includes the standard library, pandas and NumPy. Bash
runs in its own image with a small set of shell utilities. Both profiles
accept a program of at most 4,096 UTF-8 bytes. Scratch files disappear at
the end of each call. The pool captures stdout and stderr separately.
Bash returns its exit code. A Python exception returns a
short diagnosis with its line number when available.

The pool queues jobs and shares one execution slot across profiles.
OmniChat serializes sandbox calls within a reply and allows eight Python
and Bash attempts in total. The reply gives tools a shared 40-second
window. Queueing, program transfer, execution and cleanup all count
against that deadline.
A full queue or a restart is reported to the caller. Stop or disconnect
closes the socket, and the pool owns cleanup.

Tool activity says **Waiting for sandbox…** until the pool grants
admission. The call then shows **Running…** while the app sends the
program and waits for the result. If a chat stays in memory, eligible
Python and Bash results can remain in model history. SQLite saves the
visible reply and tool activity. See
[Tool history after reopening a chat](multi-tool-turns-design.md#tool-history-after-reopening-a-chat).

## Enable locally

1. Install the service for the same non-root app UID as OmniChat. Use the
   [Sandbox Pool service guide](https://github.com/Bobcat/sandbox-pool/blob/main/docs/local-pool.md).
2. On the app, set `OMNICHAT_RUN_PYTHON=1` for Python.
   Set `OMNICHAT_RUN_BASH=1` alongside it to enable Bash.
3. Bind the app to `127.0.0.1` on the configured `loopback_port` (default
   `8016`) with `--no-proxy-headers`. The sandbox
   routes require the direct local listener. A proxy can serve public chat
   using the exact `OMNICHAT_PUBLIC_ORIGIN` value and the public Host header.
