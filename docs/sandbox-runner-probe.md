# Standalone gVisor probe on dc2

This probe runs fixed BusyBox fixtures before any change to OmniChat. It
tests the runtime boundary from the [sandbox design](sandbox-run-python-design.md).
It is not a runner API and does not accept a script or upload from the app.

## Exploratory run on dc2

On 6 December 2026, an earlier lab script ran two fixed fixtures under gVisor
`release-20261130.0` on Ubuntu 24.04 and systemd 255. It ran as
`omnichat-runner`. Namespace UID 0 mapped to that non-root host user. The
workloads ran as UID 65534 with no effective capabilities. This was an
exploratory run, not evidence for the checked-in probe.

- Each run read only its own synthetic input and failed to modify it.
  Neither found the other run's file, a host-only marker or `/dev/nvidiactl`.
- Small scratch writes worked and the bounded tmpfs rejected a larger write.
  A connection to a loopback listener outside the sandbox failed.
- The launcher checked the host unit's CPU, RAM and process limits and entered
  a separately bounded cgroup per run. Its runtime check refused a missing
  path. No fixture cgroup, staging directory or runner process remained.

An earlier start under the same dedicated account failed before its workload.
gVisor tried to configure the system cgroup tree without permission. The
probe now enters its own delegated child cgroup **before** invoking gVisor.
`--ignore-cgroups` disables gVisor's cgroup management, not Linux enforcement.
The launcher verifies the caps, including zero swap, and its membership.

A separate host-only check on dc2 used two synthetic child processes.
It confirmed that `cgroup.kill` stopped one group without stopping the
other and that both groups had zero swap. It did not start gVisor.

## Verified lifecycle run on dc2

On 7 December 2026 the checked-in probe passed as `omnichat-runner` with
gVisor `release-20261130.0`. The launcher verified the pinned binary and
sidecars. Both simultaneous runs passed with separate Sentry cgroups. In
the second scenario, alpha hit its deadline, its cgroup emptied, and beta
then completed. The unit exited with status 0 in 9.899 seconds. No unit,
runner process or fixture directory remained.

```text
Commit 4941a4c87d50e760eafb6d594ad2b0106466bc49
Probe SHA-256 6b98e4859ad23b03c86c2e9118b732c9b8d60760ac339504ebe52df2019ea25f
PASS alpha: timeout stopped gVisor and emptied its cgroup
PASS beta with separate verified cgroup (Linux version 4.19.0-gvisor #1 SMP Sun Jan 10 15:06:54 PST 2016)
PASS runtime fixture suite including concurrent calls and timeout cleanup
Finished with result: success
```

The largest observed per-run cgroup peaks were 20,811,776 bytes of memory
and 42 tasks. These are fixture measurements, not workload sizing or
resource-exhaustion tests. The full log is retained locally at
`work/gvisor-probe-logs/dc2-lifecycle.rTC707.log`.

## Repeat the probe

Use Ubuntu 24.04 with systemd 255 and cgroup v2. The host needs RootlessKit,
`uidmap`, static BusyBox and ACL tools. Use the existing
`omnichat-runner` account with subordinate UID and GID ranges and no
supplementary groups. If Ubuntu's `adduser` added it to `users`, remove
that membership once with `sudo deluser omnichat-runner users`. Keep
Ubuntu's AppArmor protection enabled. No container daemon is needed.

The operator uses sudo only to start the temporary systemd unit. Ubuntu's
profile permits `/usr/bin/rootlesskit` to create a user namespace.
`newuidmap` and `newgidmap` are setuid helpers restricted to the configured
subordinate ranges. Do not prohibit those helpers with `NoNewPrivileges`
on the unit. The workload itself has that restriction, no capabilities
and a non-root UID. The runner can manage only its delegated cgroup subtree.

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

Start a temporary, network-isolated service. Keep the log in the repo's
local `work/` directory, outside the staging directory. Record the commit
only after comparing the staged script with it.

```bash
(
  set -euo pipefail
  commit=$(git rev-parse HEAD)
  git show "$commit:tests/sandbox/probe.py" | cmp - "$lab/probe.py"
  mkdir -p work
  log=$(mktemp work/gvisor-lifecycle.XXXXXX.log)
  {
    printf 'Commit %s\n' "$commit"
    sha256sum "$lab/probe.py"
    sudo systemd-run --unit=omnichat-gvisor-probe --wait --pipe --collect \
      --uid=omnichat-runner --gid=omnichat-runner \
      -p PrivateNetwork=yes -p Delegate=yes -p DelegateSubgroup=launcher \
      -p MemoryMax=384M -p MemorySwapMax=0 -p TasksMax=128 \
      -p CPUQuota=50% -p CPUQuotaPeriodSec=100ms -p RuntimeMaxSec=55s \
      /usr/bin/python3 -I -B "$lab/probe.py" </dev/null
  } 2>&1 | tee "$log"
)
```

Require exit status 0 and `PASS runtime fixture suite including concurrent
calls and timeout cleanup`. Check the per-run cgroup peaks, confirm that
the unit and staging were collected, and copy the PASS lines, commit and
digest into this record. Remove the staging directory only after saving
the log.

## Before connecting OmniChat

The live lifecycle run above is complete. Check the actual launch path with
a missing and a mismatched runtime. Exercise resource exhaustion, including
swap, and verify that the launcher can stop both runs at their caps. Bound
output and runtime logs while reading them. Keep stdin detached, launcher
imports isolated and the workload image pinned. The design also requires
runner IPC, account permissions, IPv6 and DNS tests, client disconnects,
restart cleanup and unsafe output rejection. This PR does not install a
service, migrate `ffprobe`, or expose `run_python`.
