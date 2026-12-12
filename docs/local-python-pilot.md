# Local Python pilot

The pilot lets a model send one short Python script at a time to the offline
gVisor runner. It is off by default. It accepts at most 4,096 UTF-8 bytes of
code and returns at most 4,096 bytes of plain stdout. Both stdout and stderr
have hard limits. Stderr, partial output and code are not copied into tool
activity or the journal. The runner reports script errors, setup failures
and timeouts separately. The script has an 8-second runtime budget.

The image is the pinned fixture image. Built-ins and the tested `math`
module are available. It is not a full standard-library image. There are no
attachments, downloads, `pip`, or external networking. DirectFS is off for
this profile. Sentry and gofer use different IDs from the existing Python
range. Before start the supervisor verifies the reported Sentry PID is
running the pinned executable. The staged script is one read-only, noexec
file in a fresh sandbox.
The host neither imports nor interprets it.

The launcher checks run IDs, admission deadlines, peer credentials and
cleanup receipts. Disconnect or Stop closes the request socket. Python
and CSV share one launcher slot. The launcher finishes cleanup before
accepting the next request, even if the previous client disconnected.
A turn gets at most two attempts and sends them in order.

For an active chat, complete Python call and result messages stay in model
history for the next turn. They are history, not jobs to run again. Code
and raw results are not added to the saved chat or the tool activity.
After a server restart, restored chats still have only the saved text and
activity. Durable tool history and compaction are separate work.

## Verify before enabling

The unprivileged user-unit smoke runs the original fixed Python and MP3
checks and a fixed script through the text profile. It does not expose a
tool to the model.

```bash
bash tests/sandbox/run-nested-runtime-identity-check.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime \
  --mp3 work/mp3-sandbox-lab.msf8dQ/ffprobe
```

The separate-account smoke starts one temporary launcher unit and
verifies output limits, script errors, the running Sentry's seccomp filter,
stopping a live task, timeout and cleanup. It
asks for sudo and removes its units and state afterward. It does not
start the chat app.

```bash
bash tests/sandbox/run-persistent-probe-smoke.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime --pilot
```

## Try it in OmniChat after review

Use the reviewed launcher with the [existing account, pin and unit checks](sandbox-runner-recovery.md#local-launcher).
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
