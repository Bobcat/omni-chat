# Runner startup recovery

This records the former OmniChat launcher. For the current setup, see
[Switch OmniChat to Sandbox Pool](sandbox-pool-cutover.md).

The local sandbox uses one launcher service. It owns job admission,
teardown and recovery. Each listener handles one task through cleanup
before accepting another. Python and CSV share one listener and MP3 has
its own. The separate status service described in earlier test runs is
retired from the app and launcher setup.

The recovery code takes an exclusive lock on the private state directory. It only
accepts startup under its delegated systemd unit, with the expected hard
limits and no other processes in the launcher cgroup.

Before opening the socket, it reconciles the runner's `run-<id>` cgroups with
its private staging directories. For each cgroup it writes `cgroup.kill`,
waits for `populated 0` and removes the group. It records a pending run ID
before cleanup and marks it `settled` only after staging is gone. A restart
during cleanup retries it. A failed or incomplete recovery leaves the
socket closed. The runner does
not invoke a runtime using stale state. [Linux cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html)

The Unix sockets check the configured app account's kernel UID before
reading input. Python and CSV replies include their run ID and arrive
after cleanup. If the app loses the reply, it can send a new request with
a fresh run ID. The launcher waits through cleanup before reading that
request and still checks its admission deadline.

## What has been tested

Regular tests cover recovery that fails or is interrupted, separate runner
locks, the socket status contract and refusal of wrong peer credentials.
On dc2 an unprivileged transient user unit exercised the real kernel
cleanup against two synthetic processes. The managed job stopped, its
cgroup and staging disappeared, and the launcher child stayed alive.
Reopening the state preserved the settled result. This was not a crash of
the production unit or a live gVisor workload.

To repeat the kernel check, package it from the repo root and start a
temporary user unit. This does not install a service or use sudo.

```bash
(
  set -euo pipefail
  test "$(systemctl --user show -p LoadState --value omnichat-runner-recovery-check.service)" = not-found
  stage=$(mktemp -d /tmp/omnichat-recovery-smoke.XXXXXX)
  trap 'rm -rf -- "$stage"' EXIT
  mkdir -p "$stage/src/runner"
  cp runner/{__init__,ipc,recovery}.py "$stage/src/runner/"
  cp tests/sandbox/runner_recovery_check.py "$stage/src/"
  /usr/bin/python3 -m zipapp "$stage/src" --main runner_recovery_check:main --output "$stage/check.pyz"
  systemd-run --user --unit=omnichat-runner-recovery-check --wait --pipe --collect \
    -p Delegate=yes -p DelegateSubgroup=launcher -p MemoryMax=128M -p MemorySwapMax=0 \
    -p TasksMax=16 -p CPUQuota=50% -p RuntimeMaxSec=15s -p UMask=0077 -p NoNewPrivileges=yes \
    -p RestrictAddressFamilies=AF_UNIX /usr/bin/python3 -I -B "$stage/check.pyz" </dev/null
)
```

Run the separate-account restart check from the repo root on dc2. This
requires sudo. It uses a temporary unit with unique state and runtime
directories and refuses to replace an installed or running runner. It
leaves a log under `work/gvisor-probe-logs/` and does not install a service.

```bash
bash tests/sandbox/run-runner-restart-smoke.sh
```

The check simulates a launcher crash with a synthetic job and verifies
that the app account can query the recovered run, another account cannot
connect, and a second restart preserves the result. It checks that the
status service has no new privileges and cannot open IPv4 or IPv6 sockets.
It does not launch a gVisor workload.
The startup checks accept the matching `omnichat-runner-smoke-*` directory
pair so the test waits for recovery through the real status service without
using the installed unit's state paths.

This check passed on dc2. The app UID saw `settled` for the recovered job
and `unknown` for a different ID after both restarts. The unrelated UID
could not connect. The temporary unit and its directories were removed.
See `work/gvisor-probe-logs/dc2-runner-restart.m1Oyd8.log` for the staged
source digests and results.

## Restart with a live gVisor job

Run the fixed Python probe with the staged runtime and `--restart`.

```bash
bash tests/sandbox/run-python-socket-probe.sh "$runtime_dir" --restart
```

The temporary launcher exits after the fixed guest reports readiness and
the launcher verifies its Sentry in the job cgroup. systemd stops the unit's
process tree and starts a fresh launcher. That start only runs recovery,
with no new privileges. It checks that the real job bundle is removed, the
old Sentry is gone and the run is recorded as `settled`.

This check passed on dc2 from clean `e2ea49f`. The journal shows that
systemd sent `SIGKILL` to the Sentry processes after the three-second
`SIGTERM` timeout. The 1.424 seconds reported by
`systemd-run` is the runtime of the second instance, not the full restart.
No test service or staging remained. See
`work/gvisor-probe-logs/dc2-python-socket.jFActH.log`. This tests recovery
after systemd stops the unit's process tree, not whether recovery alone
kills a live Sentry.

## Handoff from the launcher to the status service

Run the two-unit check from the repo root on dc2 with the staged runtime.

```bash
bash tests/sandbox/run-runner-handoff-smoke.sh "$runtime_dir"
```

The operator starts the fixed workload. The launcher writes an empty
receipt for its fixed run ID only after the cgroup and bundle are gone.
The status service reads that directory through a read-only mount. It
keeps `NoNewPrivileges=yes`, accepts only Unix sockets and does not start
the launcher. The app account cannot write receipts.

This check passed on dc2. The same status process returned `unknown`
before the launch and `settled` after cleanup. An unrelated ID remained
`unknown`. The workload returned `385`. Both temporary units stopped.
See `work/gvisor-probe-logs/dc2-runner-handoff.1VVsqg.log`.

The lab receipt directory lives under `/run`. The two trusted services
use the same host UID. This is a test of the handoff and the app boundary,
not an isolation boundary between the services or a deployment design.

## Local launcher

`omnichat-runner` owns the launcher and its delegated cgroup. The app uses
a separate non-root account. The launcher admits work, verifies its
runtime and cleans up its jobs.

The launcher reserves a run ID on disk before creating a job. It publishes
`settled` by moving that receipt only after the cgroup and work directory
are gone. On restart it recovers pending IDs before opening its socket.
It refuses IDs already pending or settled for Python and CSV. The
launcher explicitly refuses a request if its admission deadline has
passed or the receipt limit has been reached. The app ends its call on
timeout or disconnect. A subsequent call can connect, and the launcher
admits it only after the previous job's cleanup completes.

At the receipt limit, no new fixed Python job starts and a service restart
does not clear the limit. The MP3 profile uses only its own pending markers.
Do not delete individual receipts while the services are running. Any
manual reset must stop the app and launcher,
verify there are no pending jobs or work directories, and archive the whole
state before starting a fresh instance. Receipt retention across resets is
not part of this fixture.

Each call uses a fresh offline gVisor sandbox with a pinned runtime and
the fixed eleven-file Python image. The guest has no capabilities, uses a
read-only root and prints the fixed result after a five-second hold. There
is no request-supplied code, file, path or launch option.

RootlessKit starts the runtime inside a second user namespace. The job
requires exclusive subordinate UID and GID ranges in `/etc/subuid` and
`/etc/subgid`. Delegations supplied only by an NSS provider are not
supported. The launcher checks those files and local accounts for
overlaps. It cannot see identities or delegations from external
providers. Keep the allocated ranges exclusive across those providers.
RootlessKit still gets the existing outer range of 65,536 subordinate
IDs. The nested Python runtime maps the first 32,768 and MP3 maps the
second 32,768. Each scratch mount is private to the job and owned by
its selected runtime identity. Before starting the guest, the supervisor
checks the Sentry and gofer UIDs and GIDs against that profile. The scratch
mount is `noexec` and the image is sealed read-only. Both mounts are private to the
job. The worker refuses to start if its credentials can write to launcher
state or cgroup controls.

Before gVisor starts, the worker switches to a new, read-only tmpfs root
in its own mount namespace. It detaches the old root and closes inherited
descriptors except its streams and the supervisor handshake. The new
tree contains just the pinned runtime files, the staged image, capped
noexec scratch, four basic device nodes and job-local procfs. Kernel
sysctls under `/proc/sys` are read-only. The empty `/run`, `/dev/shm`
and `/dev/mqueue` directories do not come from the host. The old path
masks are no longer needed. The supervisor still owns host-side state
and cgroup controls and neither of its runtime peers can resolve its
root. The worker also enters a new IPC namespace.

RootlessKit gives each job a separate PID namespace. The job replaces
inherited procfs with a private mount and checks that it reports job-local
PIDs before staging either image. The launcher still owns the job cgroup
from outside the namespace and verifies that it empties after the job.

The profiles still share one launcher, the unit's resource budget and
its failure domain. Jobs within one profile use the same runtime range.
Model-generated Python remains disabled. The minimal root restricts
ordinary filesystem access. It does not replace gVisor or the kernel
isolation checks.

The [user-unit tests](sandbox-runner-probe.md#before-model-generated-python)
observed the Python runtime at UID/GID `100000` and MP3 at `132768`.
The IPC test at `1c41619` also verified the new namespace and masks for
both profiles. See `work/gvisor-probe-logs/dc2-runner-ipc-final.YNhjXM.log`.
The separate-account runs at `21699b2` exercised the root and procfs checks
through the real launcher for Python and MP3. They also verified Python
cancellation and crash recovery. See the [three test logs](sandbox-runner-probe.md#before-model-generated-python).
The system runs did not independently inspect the runtime mount trees or
observe the MP3 host IDs. With the current delegation, the expected MP3
runtime UID and GID are `198304`.

The launcher timestamps Python receipts only after cleanup, then
publishes them atomically. At startup and before admitting Python jobs
it removes settled receipts from a prior boot or at least 24 hours old. The age
uses the same boot's monotonic clock. Pending markers are never pruned
and the 4,096 receipt limit still applies. The trusted local app generates
a fresh run ID for each request. Invalid receipts make the launcher refuse
to start before opening either socket.

The unit file describes the local launcher. For a live check, run the
smoke wrapper on dc2 from the repo root. It needs the existing launcher
account. The wrapper starts a temporary launcher with fresh state.
It refuses to replace an existing unit or state and removes its own test
assets at the end. Runtime binaries go in a temporary directory under
`/usr/local/lib`. The sockets stay under `/run`, which can remain `noexec`.
The launcher needs a fully visible outer procfs to mount a fresh one in
the job. Re-test the launcher before adding unit settings that cover or
filter it, such as `ProtectKernelTunables=`, `ProtectProc=` or `ProcSubset=`.

```bash
bash tests/sandbox/run-persistent-probe-smoke.sh \
  /tmp/omnichat-runner-lab.PeBL6K/runtime
```

The smoke check sends two successive calls, reads the host runtime identities
during a live call, cancels that call, and checks recovery after a controlled
crash of the launcher. The launcher accepts a new job after it reopens
the socket. No service is installed.
The log records the commit, tracked working tree status and app and runner
source hashes. The wrapper starts a transient unit with explicit properties.
It does not run the checked-in unit files. If a browser check is requested,
the wrapper keeps its tool events next to the log only after it passes.

In the earlier two-service setup on dc2, two calls returned `385` and the status service confirmed
cleanup after cancelling a third, and it confirmed cleanup again after
systemd killed and restarted the launcher during a fourth. A new call
then returned `385`. Both temporary units and their state were removed.
After the crash, systemd waited the configured five seconds before sending
SIGKILL to the remaining Sentry processes. Stopping the unit during a live
job uses the same timeout. This is separate from Stop in OmniChat, which
cancels the job through its socket without stopping the unit.
See `work/gvisor-probe-logs/dc2-persistent-probe.lbYQMw.log`.
That run used `e670fc5` and the earlier log format, before the refusal reply
and the extra evidence fields. The refusal paths were verified only with
unit tests and local Unix sockets. The gVisor and browser runs were not
repeated for those changes.

Before the per-profile split, at `7cfb7f7`, the dc2 launcher used host UID and GID
`165536` for both Sentry and gofer. Neither process used the launcher's
UID `1001`. Two calls returned `385`, the separate status service
confirmed that a cancelled call settled, and a call after a launcher
crash and restart returned `385` again. Both temporary services and their
state were removed. See `work/gvisor-probe-logs/dc2-persistent-probe.U4fxkI.log`.

The launcher unit in `runner/systemd/` expects root-owned `launcher.pyz`,
`runtime/`, `image/` and `host-net.txt` under
`/usr/local/lib/omnichat-fixed-runner/`. The smoke wrapper shows how to
stage those exact bytes. Set `OMNICHAT_RUNNER_APP_UID` and
`OMNICHAT_FIXED_PROFILE_DIR` in `/etc/omnichat-fixed-runner.conf`. The
launcher creates its settled directory with mode `0700` at startup. The older
`omnichat-runner.service` belongs to the standalone recovery proof.

### Upgrade from the separate status service

Stop OmniChat and the launcher before replacing the launcher archive.
Stop the old status unit and clear any enablement links with
`systemctl disable --now omnichat-probe-status.service`. Check that
`/var/lib/omnichat-launcher/settled` is a directory owned by
`omnichat-runner`. Remove its old access ACL with `setfacl -b` and set
mode `0700`. Keep the receipt files for replay protection.

Remove the retired systemd unit and `status.pyz` from the installation.
Reload systemd, then start the new launcher and OmniChat. The
`omnichat-status` account may stay. Retire it only after all older
launcher archives are out of use.

## Earlier status-only recovery proof

The standalone unit lives at `tests/sandbox/recovery_probe/omnichat-runner.service`.
It expects a root-owned zipapp at `/usr/local/libexec/omnichat-runner.pyz`
and the app's numeric UID in `/etc/omnichat-runner.conf` under
`OMNICHAT_RUNNER_APP_UID`. Preserve the source paths inside the archive.
Include `runner/{__init__,ipc,recovery}.py`,
`runner/sandbox/{__init__,gvisor_lifecycle}.py` and
`tests/sandbox/recovery_probe/control_service.py`. The entry point is
`tests.sandbox.recovery_probe.control_service:main`.

The standalone proof and the fixed launcher use the same
`runner/sandbox/gvisor_lifecycle.py` create, verify, start and wait sequence. The
status service keeps `NoNewPrivileges=yes` and does not start RootlessKit.
`ffprobe` and model code remain outside this phase.
