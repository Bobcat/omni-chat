# Standalone gVisor probe on dc2

This probe runs fixed BusyBox fixtures before any change to OmniChat. It
tests the runtime boundary from the [sandbox design](sandbox-run-python-design.md).
It is not a runner API and does not accept a script or upload from the app.

## What ran on dc2

On 6 December 2026, two fixed fixtures ran under gVisor
`release-20261130.0` on Ubuntu 24.04 and systemd 255. RootlessKit ran as the
dedicated `omnichat-runner` user. Namespace UID 0 mapped to that non-root
host user. The workloads ran as UID 65534 with no effective capabilities.

- Each run read only its own synthetic input and failed to modify it.
  Neither found the other run's file, a host-only marker or `/dev/nvidiactl`.
- Small scratch writes worked and the bounded tmpfs rejected a larger write.
  A connection to a loopback listener outside the sandbox failed.
- The launcher checked the host unit's CPU, memory and process limits,
  entered a separately bounded cgroup per run, and refused a missing runtime.
  After the runs, no fixture cgroup, staging directory or runner process
  remained.

The initial launch failed closed. With no cgroup path supplied, gVisor tried
to configure the system cgroup tree. The probe now assigns each run to a
child cgroup under one delegated systemd service **before** invoking gVisor.
`--ignore-cgroups` disables gVisor's cgroup management, not Linux enforcement.
The launcher checks the limits and its membership before execution.

The checked-in probe extends the first successful smoke test. It checks the
actual Sentry PID's cgroup for both active runs, then times out one sandbox
while the other continues. **That extended path has not run on dc2 yet.**
Dedicated-account execution needs one operator launch. Host-only tests do
not substitute for it.

## Repeat the probe

Use Ubuntu 24.04 with systemd 255 and cgroup v2. The host needs RootlessKit,
`uidmap`, static BusyBox and ACL tools. Use the existing
`omnichat-runner` account with subordinate UID and GID ranges and without
administrative groups. Keep Ubuntu's AppArmor protection enabled. No
container daemon or listener is needed.

From the repo root, stage the fixed probe and the pinned amd64 distribution
in a private directory. The dedicated account gets read-only access.

```bash
lab=$(mktemp -d /tmp/omnichat-runner-lab.XXXXXX)
(
  set -euo pipefail
  install -m 0644 tests/sandbox/probe.py "$lab/probe.py"
  mkdir "$lab/runtime"
  readlink /proc/self/ns/net > "$lab/host-net.txt"
  url=https://storage.googleapis.com/gvisor/releases/release/20261130.0/x86_64
  curl -fsS --max-time 120 "$url/gvisor.tar.bz2" -o "$lab/gvisor.tar.bz2"
  cd "$lab"
  echo '8f8f9763dc3dc7df0962ad1cd694d06542154f9b56bfc5d385d94efb698a55e5bef9835841840f173725c3a8f029c33d786f6902225dbd05edeb5984fa2c2a55  gvisor.tar.bz2' | sha512sum -c -
  tar -xjf gvisor.tar.bz2 --no-same-owner --no-same-permissions -C runtime
  setfacl -Rm u:omnichat-runner:rX "$lab"
)
```

Start a temporary, network-isolated service. Sudo is for starting the unit,
not for the runner or workload.

```bash
(
  set -o pipefail
  sudo systemd-run --unit=omnichat-gvisor-probe --wait --pipe --collect \
    --uid=omnichat-runner --gid=omnichat-runner \
    -p PrivateNetwork=yes -p Delegate=yes -p DelegateSubgroup=launcher \
    -p MemoryMax=384M -p TasksMax=128 \
    -p CPUQuota=50% -p CPUQuotaPeriodSec=100ms -p RuntimeMaxSec=55s \
    /usr/bin/python3 -B "$lab/probe.py" 2>&1 | tee "$lab/lifecycle.log"
)
```

Expect a success line for both simultaneous fixtures, then a confirmed
timeout cleanup for one while the other completes. Confirm the unit was
collected and no test processes or fixture directories remain. Keep the
log with the runtime version. Remove the staged lab directory when done.

## Before connecting OmniChat

Finish the live lifecycle run. Then verify runner IPC and account
permissions, IPv6 and DNS isolation, resource exhaustion, client
disconnects, restart cleanup and unsafe output rejection as specified in
the design. This PR does not add that protocol, install a service, migrate
`ffprobe`, or expose `run_python`.
