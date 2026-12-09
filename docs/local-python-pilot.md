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

Run IDs, admission deadlines, peer credentials and cleanup receipts are
checked by the launcher. Disconnect or Stop closes the run socket. No
second Python run is sent while an earlier one is unresolved. A turn gets
at most two attempts and sends them in order.

## Verify before enabling

The unprivileged user-unit smoke runs the original fixed Python and MP3
checks and a fixed script through the text profile. It does not expose a
tool to the model.

```bash
bash tests/sandbox/run-nested-runtime-identity-check.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime \
  --mp3 work/mp3-sandbox-lab.msf8dQ/ffprobe
```

The separate-account smoke starts the two temporary runner units and
verifies output limits, script errors, the running Sentry's seccomp filter,
stopping a live task, timeout and cleanup. It
asks for sudo and removes its units and state afterward. It does not
start the chat app.

```bash
bash tests/sandbox/run-persistent-probe-smoke.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime --pilot
```

## Try it in OmniChat after review

Use the reviewed launcher and status service with the [existing account,
pin and unit checks](sandbox-runner-recovery.md#fixed-launcher-and-read-only-status-service).
Set `OMNICHAT_RUN_PYTHON=1` in the launcher environment to expose its Python
socket instead of the fixed test socket. Do not enable this on the normal
OmniChat instance.

Run one separate server as the configured app account. Do not proxy port
8027. Use an authenticated SSH tunnel if browsing from another machine
and forward local port 8027 to remote port 8027. Open `127.0.0.1:8027`,
not `localhost:8027`.
The app also refuses to offer Python on any other listener, with a remote
peer, or with proxy headers. In pilot mode it does not configure web search
or transcription.

```bash
(
  set -e
  pilot_dir=$(mktemp -d /tmp/omnichat-local-python.XXXXXX)
  trap 'rm -rf -- "$pilot_dir"' EXIT
  OMNICHAT_CHAT_DB="$pilot_dir/chats.sqlite3" OMNICHAT_RUN_PYTHON=1 \
    .venv/bin/python -m uvicorn app.main:app \
    --host 127.0.0.1 --port 8027 --workers 1 --no-proxy-headers
)
```

Open `http://127.0.0.1:8027` and ask OmniChat to use Python to sum the
squares from 1 through 1,000. The expected answer is `333833500`, with
`run_python` marked **Done** in Tool activity. The answer by itself does
not prove execution.
