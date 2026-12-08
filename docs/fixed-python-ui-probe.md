# Fixed Python probe in OmniChat

`python_probe` is off by default. It runs one fixed arithmetic script in
the temporary gVisor unit and accepts only `385` as a successful result.
It takes no arguments and receives no chat text, files, or model code.
It is a text-chat test, not the `run_python` tool.

Run the probe from the repo root on dc2. Use the existing staged runtime.

```bash
bash tests/sandbox/run-python-socket-probe.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime --external-client
```

The wrapper prints the one-shot socket path and asks for sudo. Use that
path in a separate loopback-only OmniChat instance with a fresh chat DB.
Run OmniChat as the operator who started the probe. Do not put this test
instance behind the public proxy.

```bash
(
  set -e
  probe_dir=$(mktemp -d /tmp/omnichat-ui-check.XXXXXX)
  trap 'rm -rf -- "$probe_dir"' EXIT
  OMNICHAT_CHAT_DB="$probe_dir/chats.sqlite3" \
  OMNICHAT_PYTHON_PROBE_SOCKET=/tmp/omnichat-python-socket.Abc123/wire/fixture.sock \
    .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8007
)
```

Replace the example socket path with the printed one. Open
`http://127.0.0.1:8007` and send “Voer de vaste Python-proef uit en geef de
uitkomst.” Check **Tool activity** for `python_probe` and the reply for
`385`. The launcher accepts one request and waits up to 45 seconds for it.
The tool is not offered before the socket is ready or after an attempt.

For the stop check, run the wrapper again with `--external-hold` and start
the test app with the new socket path. Stop the reply once the guest is
running. The probe log should show `PASS fixed guest is ready for the
external cancellation check`, then `alpha: client disconnected. Fixture
teardown confirmed.` No other launch is attempted. A deadline or an
invalid reply is also a tool error, never a retry.

## Live check on dc2

On 8 December 2026, Chromium sent a text prompt to a separate local
OmniChat instance using Gemma 4 26B. The UI showed `python_probe` as done
and the model reported `385`. The normal runner log is
`work/gvisor-probe-logs/dc2-python-socket.3Mck9o.log`.

In a second run, Chromium clicked **Stop reply** after the guest reported
readiness. The runner saw the disconnect, emptied the cgroup, and confirmed
teardown. See `work/gvisor-probe-logs/dc2-python-socket.cghE2q.log`.
No temporary app, runner unit, or staging directory remained.
