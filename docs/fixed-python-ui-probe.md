# Fixed Python probe in OmniChat

This records the former OmniChat launcher. For the current setup, see
[Switch OmniChat to Sandbox Pool](sandbox-pool-cutover.md).

This records the retired chat probe. The live chat no longer offers
`python_probe`. The [local Python pilot](local-python-pilot.md) replaces
it. The fixed launcher profile remains only for the test fixtures.

The old `python_probe` ran one fixed arithmetic script in
a fresh gVisor sandbox and accepts only `385` as a successful result.
It takes no arguments and receives no chat text, files, or model code.
It is a text-chat test, not the `run_python` tool.

## Evidence from the former chat probe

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
