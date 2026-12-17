# Local Python pilot

The pilot lets a model send one short Python script at a time to the offline
gVisor runner. It is off by default. It accepts at most 4,096 UTF-8 bytes of
code and returns up to 16 KiB of plain stdout. Longer output is clipped and
marked as incomplete. The runner stops the job above 64 KiB of stdout or
4 KiB of stderr. For a stdout stop, it also returns the clipped text and marks
the job as stopped. The journal and tool activity contain status only.
Script errors, setup failures and timeouts have separate outcomes.
The script has an 8-second runtime budget. Python exceptions include a
single diagnostic line of up to 512 UTF-8 bytes in the model's tool result.

The read-only image includes the CPython 3.12 standard library, NumPy and
pandas. The runner stages the script and, when selected, one CSV from the
chat as read-only, noexec files. Each job gets a fresh sandbox with 2 GiB
of RAM, zero swap and a CPU quota of two cores. The sandbox has no external
network or package installer. DirectFS is off. Before starting the job,
the supervisor verifies that the Sentry process is running the pinned
executable.

The launcher checks run IDs, admission deadlines, peer credentials and
cleanup receipts. Disconnect or Stop closes the request socket. Python
and CSV share one launcher slot. The launcher finishes cleanup before
accepting the next request, even if the previous client disconnected.
OmniChat waits for that slot within the caller's deadline. A busy runner
keeps Bash and Python in the tool list. Cancelling a waiting call removes
it before it can connect to the launcher.
A turn gets at most eight Bash and Python attempts combined, within the
40-second tool window. The model then has time for its final reply.

On the local listener, `OMNICHAT_RUN_BASH=1` in the app environment adds
`bash` alongside `run_python` for every chat model. Both tools share the
same launcher slot, runtime limits and read-only input. Each call starts
in a fresh sandbox. Bash and its utilities come from the pinned image.

For a completed text turn, Bash and Python calls and results stay in model
history while the chat is in memory if every call passed preparation and used
Bash or Python without a CSV. SQLite saves the visible text and tool activity.
See [Tool history after reopening a chat](multi-tool-turns-design.md#tool-history-after-reopening-a-chat).

## Verify before enabling

Build the Python libraries as a regular user on the Ubuntu x86-64 runner
host. The script copies the pinned wheels and system libraries without
importing them. The build and pilot smoke tests report packages whose
versions differ from `runner/python-system-packages.lock`. After an Ubuntu
package update, refresh the lock and review the new archive and image hashes
before deploying. The launcher verifies the assets before opening the
Python socket.

```bash
mkdir -p work/python-image/wheels
.venv/bin/python -I -m pip --isolated download \
  --index-url https://pypi.org/simple --only-binary=:all: --require-hashes --no-deps \
  -r runner/python-packages.lock --dest work/python-image/wheels
/usr/bin/python3 -B -m runner.build_python_image \
  work/python-image/wheels work/python-image/python-libs.tar
```

The unprivileged user-unit smoke checks the original arithmetic fixture and
runs a fixed script in the new Python image. It checks the identities of
both guests and keeps the model out of the test.

```bash
bash tests/sandbox/run-nested-runtime-identity-check.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime \
  --pilot work/python-image/python-libs.tar
```

The separate-account smoke starts one temporary launcher unit and
verifies output limits, script errors, the running Sentry's seccomp filter,
stopping a live task, timeout and cleanup. It
asks for sudo and removes its units and state afterward. It does not
start the chat app.

```bash
bash tests/sandbox/run-persistent-probe-smoke.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime --pilot work/python-image/python-libs.tar
```

## Try it in OmniChat after review

Use the reviewed launcher with the [existing account, pin and unit checks](sandbox-runner-recovery.md#local-launcher).
Install `python-libs.tar` next to `launcher.pyz` with owner `root:root`
and mode `0444`. Stage the files listed in `BASH_IMAGE_HASHES` under
`image/` using the same owner and mode. The launcher checks those pins
before opening the Python socket. Install the matching
`omnichat-launcher.service` so its
memory and CPU limits match the launcher's startup checks.
Set `OMNICHAT_RUN_PYTHON=1` in the launcher environment to expose its Python
socket instead of the fixed test socket. The socket is local. Never make
the Python tool available through the public proxy.

Use the existing local OmniChat listener on dc2 at `127.0.0.1:8016`.
Keep it on loopback. Use the existing authenticated tunnel if browsing
from another machine. The public listener on dc1 stays on port 8006.
The app also refuses to offer Python on any other listener, with a remote
peer, or with proxy headers. Web search keeps its own configuration.
Transcription stays disabled in the Python pilot and on instances with
`OMNICHAT_PUBLIC_ORIGIN` set. Upload inspection is isolated, but the
transcription worker still decodes the original file.

For a TLS-terminating proxy, set `OMNICHAT_PUBLIC_ORIGIN` to the exact public
HTTPS origin. The proxy must preserve the public Host and send forwarding
headers. Keep `--no-proxy-headers` on OmniChat so forwarding headers do not
change the app's view of the connection.

To start a disposable local instance instead, free port 8016 first.

```bash
(
  set -e
  pilot_dir=$(mktemp -d /tmp/omnichat-local-python.XXXXXX)
  trap 'rm -rf -- "$pilot_dir"' EXIT
  OMNICHAT_CHAT_DB="$pilot_dir/chats.sqlite3" OMNICHAT_RUN_PYTHON=1 \
    .venv/bin/python -m uvicorn app.main:app \
    --host 127.0.0.1 --port 8016 --workers 1 --no-proxy-headers
)
```

Open `http://127.0.0.1:8016` and ask OmniChat to use Python to sum the
squares from 1 through 1,000. The expected answer is `333833500`, with
`run_python` marked **Done** in Tool activity. The answer by itself does
not prove execution.
