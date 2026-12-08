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
uitkomst.” Check that **Tool activity** shows `python_probe` as **Done**
and the reply reports `385`. The number alone does not prove a tool ran.
The launcher accepts one request and waits up to 45 seconds for it.
The tool is not offered before the socket is ready or after an attempt.

For the stop check, run the wrapper again with `--external-hold` and start
the test app with the new socket path. Follow the printed log path in a
separate terminal with `tail -f`. Click **Stop reply** within the guest's
five-second hold after the log reports readiness. The wrapper only passes
if the guest reports readiness, the runner stops it before normal
completion, and teardown is confirmed.

A deadline or invalid reply is a tool error, never a retry. The stop check
uses the local server's ASGI 2.3 disconnect listener. Before supporting
longer sandbox calls, verify that cancellation reaches the runner regardless
of the server's ASGI version. See the [remaining sandbox checks](sandbox-runner-probe.md#before-model-generated-python).

## Live check on dc2

On 8 December 2026, Chromium sent a text prompt to a separate local
OmniChat instance using Gemma 4 26B. The UI showed `python_probe` as
**Done**, the model reported `385`, and the runner logged `PASS sent 385
to the external client`. The runner log is
`work/gvisor-probe-logs/dc2-python-socket.wVxN4v.log`.

In a second run, Chromium saw **Running…** and clicked **Stop reply**
after the guest reported readiness. The runner saw the disconnect,
emptied the cgroup, and confirmed teardown. See
`work/gvisor-probe-logs/dc2-python-socket.cEuhjK.log`.

Each log has a matching `.ui-events.json` with the tool status read from the
browser and the tested app source hashes. No temporary app, runner unit,
or staging directory remained.
