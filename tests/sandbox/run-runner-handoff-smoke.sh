#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
test "$#" -eq 1
runtime=$1
test "$(id -u)" -ne 0
test "$(id -u)" -ne "$(id -u omnichat-runner)"
test "$(id -Gn omnichat-runner)" = omnichat-runner

unit=omnichat-runner.service
test "$(systemctl show -p LoadState --value "$unit")" = not-found
test "$(systemctl show -p LoadState --value omnichat-gvisor-probe.service)" = not-found
stage=$(mktemp -d /tmp/omnichat-handoff-package.XXXXXX)
assets=
state=
created=0
attempted=0
started_at=

cleanup() {
  if (( attempted )); then
    if test "$(systemctl show -p StateDirectory --value "$unit")" = "$state"; then
      sudo -n journalctl -u "$unit" --since "@$started_at" -n 25 --no-pager -o cat >>"$log" || true
      if ! sudo -n systemctl stop "$unit"; then
        printf 'Could not stop the temporary status unit. Its staging was left intact.\n' >&2
        return 1
      fi
    elif test "$(systemctl show -p LoadState --value "$unit")" != not-found; then
      printf 'Could not confirm the status unit owns the test state. Its staging was left intact.\n' >&2
      return 1
    fi
  fi
  if (( created )); then
    sudo -n rm -rf --one-file-system -- "/var/lib/$state" || return 1
  fi
  if [[ $assets =~ ^/run/omnichat-runner-handoff\.[A-Za-z0-9]{6}$ ]]; then
    sudo -n rm -rf --one-file-system -- "$assets" || return 1
  fi
  rm -rf -- "$stage"
}
trap 'cleanup || exit 1' EXIT

mkdir -p "$stage/src/runner/sandbox" "$stage/src/tests/sandbox/recovery_probe" work/gvisor-probe-logs
cp runner/{__init__,ipc,recovery,status}.py "$stage/src/runner/"
cp runner/sandbox/{__init__,gvisor_lifecycle}.py "$stage/src/runner/sandbox/"
cp tests/sandbox/recovery_probe/control_service.py "$stage/src/tests/sandbox/recovery_probe/"
cp tests/sandbox/runner_handoff_status.py "$stage/src/"
/usr/bin/python3 -I -B -m zipapp "$stage/src" --main runner_handoff_status:main --output "$stage/status.pyz"
log=$(mktemp work/gvisor-probe-logs/dc2-runner-handoff.XXXXXX.log)
printf 'Log: %s/%s\n' "$PWD" "$log"
{
  printf 'Commit %s\n' "$(git rev-parse HEAD)"
  sha256sum "$stage/src"/runner/{,sandbox/}*.py "$stage/src/tests/sandbox/recovery_probe/control_service.py" \
    "$stage/src/runner_handoff_status.py" "$stage/status.pyz"
} >>"$log"

sudo -v
assets=$(sudo -n mktemp -d /run/omnichat-runner-handoff.XXXXXX)
[[ $assets =~ ^/run/omnichat-runner-handoff\.[A-Za-z0-9]{6}$ ]]
state="omnichat-runner-smoke-${assets##*.}"
test ! -e "/run/$state"
test ! -L "/run/$state"
sudo -n mkdir -m 0700 "/var/lib/$state"
created=1
sudo -n chown omnichat-runner:omnichat-runner "/var/lib/$state"
sudo -n chmod 0711 "$assets"
sudo -n install -m 0644 "$stage/status.pyz" "$assets/status.pyz"
sudo -n install -d -m 0700 -o omnichat-runner -g omnichat-runner -- \
  "$assets/settled" "/var/lib/$state/settled"
test ! -w "$assets/settled"
printf 'PASS app account cannot write launcher receipts\n' | tee -a "$log"
test "$(systemctl show -p LoadState --value "$unit")" = not-found

started_at=$(date +%s)
attempted=1
sudo -n systemd-run --unit="$unit" --no-block --collect --uid=omnichat-runner --gid=omnichat-runner \
  --setenv="OMNICHAT_RUNNER_APP_UID=$(id -u)" \
  -p Type=exec -p "StateDirectory=$state" -p StateDirectoryMode=0700 \
  -p "RuntimeDirectory=$state" -p RuntimeDirectoryMode=0700 -p UMask=0077 \
  -p "BindReadOnlyPaths=$assets/settled:/var/lib/$state/settled" \
  -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectHome=yes -p ProtectSystem=strict \
  -p NoNewPrivileges=yes -p RestrictAddressFamilies=AF_UNIX \
  -p Delegate=yes -p DelegateSubgroup=launcher -p MemoryMax=384M -p MemorySwapMax=0 \
  -p TasksMax=128 -p CPUQuota=50% -p CPUQuotaPeriodSec=100ms \
  -p KillMode=control-group -p TimeoutStopSec=5s -p RuntimeMaxSec=55s \
  /usr/bin/python3 -I -B "$assets/status.pyz" >>"$log" 2>&1
status_socket="/run/$state"
/usr/bin/python3 -I -B "$assets/status.pyz" before "$status_socket" | tee -a "$log"
status_pid=$(systemctl show -p MainPID --value "$unit")
test "$status_pid" -gt 1

OMNICHAT_PROBE_HANDOFF="$assets" bash tests/sandbox/run-python-socket-probe.sh "$runtime" --handoff | tee -a "$log"
/usr/bin/python3 -I -B "$assets/status.pyz" after "$status_socket" | tee -a "$log"
test "$(systemctl show -p MainPID --value "$unit")" = "$status_pid"
printf 'PASS launcher finished while the same read-only status service stayed up\n' | tee -a "$log"
