# Standalone gVisor probe on dc2

This records the former OmniChat launcher. For the current setup, see
[Switch OmniChat to Sandbox Pool](sandbox-pool-cutover.md).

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

## Fixed Python over the local socket

On 7 December 2026 a temporary dc2 unit accepted one Unix socket request
from the lab operator. The runner checked the peer's UID and used only the
fixed arithmetic script. The request carried no code, arguments or paths.
The runner checked the staged Python files by digest and verified the Sentry's
cgroup. The guest checked its gVisor marker, non-root UID and GID, and zero
effective capabilities.

```text
PASS runner verified runtime, image and host limits
alpha cgroup empty (memory.peak=31809536, pids.peak=34)
PASS Unix socket returned verified gVisor Python stdout: 385
Finished with result: success
```

The reply followed cgroup cleanup and deletion of the runtime state. The unit
exited with status 0 in 2.854 seconds. That fixture slept for two seconds so
the runner can inspect the Sentry cgroup. The rest of the unit time was not
broken down by step. This is not a Python startup benchmark.

No unit, runner process or fixture directory remained. The locally retained log
`work/gvisor-probe-logs/dc2-python-socket.AIayPa.log` records the script and
Python inventory digests. The script digests match commit `2275ad2`.
New logs also record the commit, the probe source status and the full Python
inventory.

The runner's private umask initially made the guest directories
untraversable by UID 65534. The probe now sets the intended guest modes
explicitly. The staging directories remain private and the guest root is
read-only.

To run the current probe, set `runtime_dir` to the verified distribution's
`runtime` directory and run the wrapper from the repo root. It asks for sudo
to start the temporary unit and keeps the log under `work/gvisor-probe-logs/`.

```bash
bash tests/sandbox/run-python-socket-probe.sh "$runtime_dir"
```

## Check the Sentry before running Python

The launch path separates `runsc create` from `runsc start`.
The pinned gVisor release writes the Sentry PID at the end of `create`.
The launcher checks that PID's cgroup and its limits before allowing
`start`. The arithmetic script no longer needs a pause for inspection.
The dc2 run at `b1581a3` failed when `runsc wait` missed a fast exit.
See `work/gvisor-probe-logs/dc2-python-socket.ByaoxE.log`. The launcher now
adopts the Sentry as a Linux child subreaper and reads its exit status from
the kernel. It rejects a Sentry it has not adopted.
[OCI lifecycle](https://specs.opencontainers.org/runtime-spec/runtime/)
[gVisor PID file](https://github.com/google/gvisor/blob/release-20261130.0/runsc/container/container.go#L387-L393)
[Linux child subreapers](https://www.man7.org/linux/man-pages/man2/PR_SET_CHILD_SUBREAPER.2const.html)

On 7 December 2026, the live dc2 run at `8eeed94` verified the Sentry before
starting Python. It emptied the cgroup before returning `385` over the
socket. The unit exited with status 0 after 1.217 seconds, with no inspection
pause. No unit, runner process or fixture directory remained. The verified
log is `work/gvisor-probe-logs/dc2-python-socket.m4f2OO.log`.

On 8 December 2026, the dc2 probe passed from a clean checkout of
`e2ea49f`. It verified the Sentry, emptied the cgroup and returned `385`.
The unit exited with status 0 after 1.200 seconds. The staged source hashes
match the commit. See `work/gvisor-probe-logs/dc2-python-socket.GVo1Ju.log`.

Each connection accepts one request. EOF, a reset or extra request bytes trigger
cancellation. The runner signals its inner supervisor through a marker in
the private work directory, outside the guest root. The inner supervisor
reaps the launcher, empties the cgroup and deletes runtime state. No reply
is sent to a disconnected client. The transient unit limits the full tree if
the supervisor stalls.

Run the two-job disconnect check with the same wrapper and staged runtime.

```bash
bash tests/sandbox/run-python-socket-probe.sh "$runtime_dir" --disconnect
```

Both fixed guests report readiness before the client closes the alpha
connection. The probe requires alpha to stop on that disconnect, verifies
that the beta cgroup is still populated after alpha is removed, and checks
that beta returns `385` and cleans up normally. Both jobs use the same
unit budget and separate job cgroups. The readiness reply exists only in
this test mode.

The dc2 run from clean `e2ea49f` passed. Alpha's cgroup was removed while
beta's still contained processes. Beta returned `385` and its cgroup was
removed. The unit exited with status 0 after 6.401 seconds, including the
fixture's five-second hold. No unit, runner process or fixture directory
remained. See `work/gvisor-probe-logs/dc2-python-socket.1jxqvg.log`.

The regular tests cover refusal before start, deadlines, cancellation,
bounded output and cleanup order. See the [synthetic restart check](sandbox-runner-recovery.md#what-has-been-tested)
and the [restart with a live gVisor job](sandbox-runner-recovery.md#restart-with-a-live-gvisor-job)
for the separate recovery tests.

## Before model-generated Python

The fixed-script run used detached stdin, isolated launcher imports, a peer
UID check and bounded launch output. Its manifest verifies the staged host
files. It does not pin the Python build across system upgrades.

The fixed, opt-in UI probe does not run model code. Before adding that capability:

- Pin the workload image. Exercise missing and mismatched runtimes in the
  live launch path.
- The live launcher now checks the minimal runtime mount tree for both
  profiles. Before using more slots, observe that tree independently
  under the system units and measure the MP3 runtime IDs there.
- Verify the separate app and runner accounts and their permissions. Test
  the design protocol for input and output bytes and run status queries.
- Exercise two concurrent runs at their resource caps, including swap.
  Confirm each stops within its limits and runtime output stays bounded.
- Test IPv6 and DNS isolation, client disconnects, restart cleanup and
  rejection of unsafe output.

Run the [persistent fixed probe](sandbox-runner-recovery.md#fixed-launcher-and-read-only-status-service)
with `--identity-only` to record the host credentials of Sentry and gofer
while one fixed guest is alive. OmniChat cannot read the private job
cgroup. The test runs a read-only observer as `omnichat-runner` without
giving the app access. It does not try to move processes or write runner
state. The measurement does not prove that runtime processes cannot write
receipts or move to another cgroup, even if they use different UIDs.

On dc2, the persistent fixed probe used host UID and GID `1001` for Sentry and
gofer, the same IDs as `omnichat-runner`. Cancellation and cleanup still
worked. This measured shared credentials, not an escape from gVisor. The
log for `7953a63` is `work/gvisor-probe-logs/dc2-persistent-probe.wCtLbL.log`.

A separate test ran the same fixed arithmetic guest in a nested user
namespace. It used the existing subordinate IDs and did not add accounts
or host privileges. The nested credentials could not write a disposable
supervisor file or the supervisor's `cgroup.procs`. Sentry and gofer ran
under subordinate host UID `100000`, the guest returned `385`, and the
job cgroup was removed. The writable tmpfs was `noexec`. The pinned image
had its own read-only mount. See
`work/gvisor-probe-logs/dc2-nested-runtime-identity.sUrsIx.log` at `7cfb7f7`.

Repeat the separate test from the repo root on dc2 without sudo. It uses
the current account's subordinate IDs and a temporary delegated user unit.

```bash
bash tests/sandbox/run-nested-runtime-identity-check.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime
```

The fixed launcher uses the same nested setup. Before starting Python it
checks the Sentry and gofer identities in the job cgroup, rechecks the
limits and checks for cancellation. The full persistent smoke also observes
the host identities during cancellation and covers restart recovery. The
separate user-unit test does not exercise those two services. Neither test
accepts Python input.

To also verify the separate MP3 range, pass the pinned parser. The check
observes both profiles' Sentry and gofer identities before guest start.
It requires the fixed Python result, the duration of a synthetic MP3,
and removal of both job cgroups. Each worker must see a sealed minimal
root, fresh procfs and a separate IPC namespace. An inert test socket
outside the root must stay invisible in both workers and intact outside.
The host mount views must remain unchanged. No service is installed.

```bash
bash tests/sandbox/run-nested-runtime-identity-check.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime \
  --mp3 work/mp3-sandbox-lab.msf8dQ/ffprobe
```

At `53b5ce5`, the user-unit smoke observed host UID/GID `100000` for
Python and `132768` for MP3. Python returned `385`, MP3 returned 2,400 ms,
and both cgroups were removed. See
`work/gvisor-probe-logs/dc2-profile-split-final.XrdCQz.log`. A separate
user-unit run confirmed that an MP3 upload completed during a live
Python job. See `work/gvisor-probe-logs/dc2-profile-split-overlap.kih2Nf.log`.

At `1c41619`, the user-unit smoke also verified a fresh IPC namespace and
empty, read-only masks for both profiles. Python returned `385` and MP3
returned 2,400 ms. Both cgroups were removed, and the IPC mount views
outside the jobs were unchanged. See
`work/gvisor-probe-logs/dc2-runner-ipc-final.YNhjXM.log`.

At `b41857c`, the user-unit smoke verified all three masked directories
and the `/var/run` alias. Both profiles returned their expected result,
and the mount views outside the jobs stayed unchanged. A second user-unit
test confirmed that the app-facing sockets under `/run` still worked.
See `work/gvisor-probe-logs/dc2-runner-socket-mask-final.yS1OlU.log` and
`work/gvisor-probe-logs/dc2-runner-sockets-final.eg3cIb.log`. Neither test
used the separate system accounts.

At `3e40c94`, both workers used private procfs and IPC and the three
directory masks. Python returned `385`, MP3 returned 2,400 ms and both
cgroups were removed. See `work/gvisor-probe-logs/dc2-runner-pid-final.9Jiaah.log`.
This user-unit smoke does not exercise the persistent launcher.

At `21699b2`, the user unit observed both sealed roots, a hidden test
socket, the separate host IDs and removal of both job cgroups. See
`work/gvisor-probe-logs/dc2-runner-root-final.9sEBcC.log`.
The separate-account system run
`work/gvisor-probe-logs/dc2-persistent-probe.O623OI.log` ran Python and
MP3 at the same time and verified upload limits and cleanup.
`work/gvisor-probe-logs/dc2-persistent-probe.Jg7QcM.log` verified two
successive Python calls, cancellation and launcher crash recovery.

The four refreshed image files at that commit came from Ubuntu amd64
packages `libc6 2.39-0ubuntu8.13` and `libexpat1 2.6.1-2ubuntu0.9`.
The extracts matched the files on dc2 byte for byte after the downloaded
packages were checked against their APT SHA-256 metadata.

The one-shot lab does not install a service, migrate `ffprobe`, or expose
`run_python`. The [sandbox design](sandbox-run-python-design.md) defines the
full acceptance tests.
