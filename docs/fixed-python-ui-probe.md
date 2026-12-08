# Fixed Python probe in OmniChat

`python_probe` is off by default. It runs one fixed arithmetic script in
a fresh gVisor sandbox and accepts only `385` as a successful result.
It takes no arguments and receives no chat text, files, or model code.
It is a text-chat test, not the `run_python` tool.

## Use the local services

Start the launcher and the status service as described in the
[runner notes](sandbox-runner-recovery.md#fixed-launcher-and-read-only-status-service).
Then start a separate loopback-only OmniChat instance with a fresh chat DB.
Run it as the app account configured in the two units. Do not put this
test instance behind the public proxy.

```bash
(
  set -e
  probe_dir=$(mktemp -d /tmp/omnichat-ui-check.XXXXXX)
  trap 'rm -rf -- "$probe_dir"' EXIT
  OMNICHAT_CHAT_DB="$probe_dir/chats.sqlite3" \
  OMNICHAT_FIXED_PYTHON_PROBE=1 \
    .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8007
)
```

Open `http://127.0.0.1:8007` and send “Voer de vaste Python-proef uit en geef de
uitkomst.” Check that **Tool activity** shows `python_probe` as **Done**
and the reply reports `385`. The number alone does not prove a tool ran.
Run `journalctl -fu omnichat-launcher` in a separate terminal. In a new
chat, send the same prompt. Wait for `Fixed guest ready` before clicking
**Stop reply** during the guest's five-second hold. No new services are
needed. Once the journal shows `Fixed job settled`, another text turn can
offer the tool again. A timeout or invalid reply is an error, never a retry.

OmniChat listens for `http.disconnect` independently of the ASGI version.
Route tests cover both 2.3 and 2.4. The
[remaining sandbox checks](sandbox-runner-probe.md#before-model-generated-python)
still apply before model-generated Python.

On dc2, Chromium and Gemma 4 showed `python_probe` as **Done** with `385`
using the fixed launcher. The model did not start a new guest on the
follow-up, so this browser run did not exercise **Stop reply**. The app
client's separate live test confirmed cancellation and recovery.

At `7cfb7f7`, a separate loopback test used a scripted model to guarantee
three tool calls. Chromium showed `385` and **Done**, clicked **Stop reply**
after the next gVisor guest reported readiness, and showed **Reply stopped.**
The launcher then confirmed teardown. The next call returned `385` without
restarting the launcher. See
`work/gvisor-probe-logs/dc2-nested-browser-stop.TI71pF.json`. This browser
test used temporary sockets under one account. The separate launcher and
status accounts were checked in the [persistent smoke test](sandbox-runner-recovery.md#fixed-launcher-and-read-only-status-service).

## Earlier one-shot check on dc2

On 8 December 2026, Chromium sent a text prompt to a separate local
OmniChat instance using Gemma 4 26B and the temporary one-shot launcher.
The UI showed `python_probe` as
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
