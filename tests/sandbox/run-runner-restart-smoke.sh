#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
test "$#" -eq 0
test "$(id -u)" -ne 0
test "$(id -Gn omnichat-runner)" = omnichat-runner
test "$(id -u)" -ne "$(id -u omnichat-runner)"
test "$(id -u)" -ne "$(id -u nobody)"

unit=omnichat-runner.service
test "$(systemctl show -p LoadState --value "$unit")" = not-found
stage=$(mktemp -d /tmp/omnichat-runner-package.XXXXXX)
assets=
lab=
attempted=0
started_at=

cleanup() {
  local result=$?
  local stopped=1
  trap - EXIT
  if (( attempted )); then
    if test "$(systemctl show -p StateDirectory --value "$unit")" = "$lab"; then
      if (( result )); then
        sudo -n journalctl -u "$unit" --since "@$started_at" -n 35 --no-pager -o cat >>"$log" || true
        tail -n 20 -- "$log"
      fi
      sudo -n systemctl stop "$unit" || stopped=0
    elif test "$(systemctl show -p LoadState --value "$unit")" != not-found; then
      stopped=0
    fi
  fi
  if (( stopped )); then
    if (( attempted )) && [[ $lab =~ ^omnichat-runner-smoke-[A-Za-z0-9]{6}$ ]]; then
      sudo -n rm -rf -- "/var/lib/$lab" || result=1
    fi
    if [[ $assets =~ ^/run/omnichat-runner-assets\.[A-Za-z0-9]{6}$ ]]; then
      sudo -n rm -f -- "$assets/restart.pyz" || result=1
      sudo -n rmdir -- "$assets" || result=1
    fi
  else
    printf 'Test unit could not be confirmed stopped. Its staging was left intact.\n' >&2
    result=1
  fi
  rm -rf -- "$stage"
  exit "$result"
}
trap cleanup EXIT

mkdir -p "$stage/src/runner/sandbox" "$stage/src/tests/sandbox/recovery_probe" work/gvisor-probe-logs
cp runner/{__init__,ipc,recovery,status}.py "$stage/src/runner/"
cp runner/sandbox/{__init__,gvisor_lifecycle}.py "$stage/src/runner/sandbox/"
cp tests/sandbox/recovery_probe/control_service.py "$stage/src/tests/sandbox/recovery_probe/"
cp tests/sandbox/runner_restart_smoke.py "$stage/src/"
/usr/bin/python3 -m zipapp "$stage/src" --main runner_restart_smoke:main --output "$stage/restart.pyz"
log=$(mktemp work/gvisor-probe-logs/dc2-runner-restart.XXXXXX.log)
printf 'Log: %s/%s\n' "$PWD" "$log"
{
  printf 'Commit %s\n' "$(git rev-parse HEAD)"
  sha256sum "$stage/src"/runner/{,sandbox/}*.py "$stage/src/tests/sandbox/recovery_probe/control_service.py" \
    "$stage/src/runner_restart_smoke.py" "$stage/restart.pyz"
} >>"$log"

sudo -v
assets=$(sudo -n mktemp -d /run/omnichat-runner-assets.XXXXXX)
lab="omnichat-runner-smoke-${assets##*.}"
test ! -e "/var/lib/$lab"
test ! -L "/var/lib/$lab"
test ! -e "/run/$lab"
test ! -L "/run/$lab"
sudo -n chmod 0755 "$assets"
sudo -n install -m 0644 "$stage/restart.pyz" "$assets/restart.pyz"
test "$(systemctl show -p LoadState --value "$unit")" = not-found

started_at=$(date +%s)
attempted=1
sudo -n systemd-run --unit="$unit" --no-block --collect --uid=omnichat-runner --gid=omnichat-runner \
  --setenv="OMNICHAT_RUNNER_APP_UID=$(id -u)" \
  -p Type=exec -p "StateDirectory=$lab" -p StateDirectoryMode=0700 \
  -p "RuntimeDirectory=$lab" -p RuntimeDirectoryMode=0700 -p UMask=0077 \
  -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectHome=yes -p ProtectSystem=strict \
  -p NoNewPrivileges=yes -p RestrictAddressFamilies=AF_UNIX \
  -p Delegate=yes -p DelegateSubgroup=launcher -p MemoryMax=384M -p MemorySwapMax=0 \
  -p TasksMax=128 -p CPUQuota=50% -p CPUQuotaPeriodSec=100ms \
  -p KillMode=control-group -p TimeoutStopSec=5s -p RuntimeMaxSec=45s \
  -p Restart=on-failure -p RestartSec=2s \
  /usr/bin/python3 -I -B "$assets/restart.pyz" >>"$log" 2>&1
runtime="/run/$lab"
/usr/bin/python3 -I -B "$assets/restart.pyz" status "$runtime" | tee -a "$log"
test "$(systemctl show -p NRestarts --value "$unit")" = 1
sudo -n -u nobody /usr/bin/python3 -I -B "$assets/restart.pyz" denied "$runtime" | tee -a "$log"

old_pid=$(systemctl show -p MainPID --value "$unit")
test "$old_pid" -gt 1
test "$(systemctl show -p StateDirectory --value "$unit")" = "$lab"
sudo -n systemctl kill --kill-whom=main --signal=KILL "$unit"
for attempt in {1..100}; do
  pid=$(systemctl show -p MainPID --value "$unit")
  if test "$pid" -gt 1 && test "$pid" -ne "$old_pid"; then
    break
  fi
  sleep 0.1
done
test "$pid" -gt 1
test "$pid" -ne "$old_pid"
/usr/bin/python3 -I -B "$assets/restart.pyz" status "$runtime" | tee -a "$log"
test "$(systemctl show -p NRestarts --value "$unit")" = 2
printf 'PASS automatic restart preserved the recovered run status\n' | tee -a "$log"
