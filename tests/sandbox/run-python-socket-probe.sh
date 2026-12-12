#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
runtime=${1:?Pass the already staged gVisor runtime directory}
shift
if (( $# > 0 )); then
  test "$#" -eq 1
  case "$1" in
    --disconnect|--restart|--handoff|--external-client|--external-hold) ;;
    *) exit 2 ;;
  esac
fi
unit=omnichat-gvisor-probe.service
runtime_limit=55s
external=0
if [[ ${1:-} == --external-client || ${1:-} == --external-hold ]]; then
  external=1
  runtime_limit=80s
fi
state_name=
attempted=0
service_options=()
test "$(id -u)" -ne 0
test "$(id -Gn omnichat-runner)" = omnichat-runner
test "$(systemctl show -p LoadState --value "$unit")" = not-found

lab=$(mktemp -d /tmp/omnichat-python-socket.XXXXXX)
cleanup() {
  if (( attempted )); then
    if test "$(systemctl show -p LoadState --value "$unit")" != not-found; then
      if ! test "$(systemctl show -p StateDirectory --value "$unit")" = "$state_name" ||
         ! sudo -n systemctl stop "$unit"; then
        printf 'Could not confirm the restart probe is stopped. Its staging was left intact.\n' >&2
        return 1
      fi
    fi
    sudo -n rm -rf --one-file-system -- "/var/lib/$state_name" || return 1
  fi
  rm -rf -- "$lab"
}
trap 'cleanup || exit 1' EXIT
mkdir -m 0700 -- "$lab/wire"
cp -a -- "$runtime" "$lab/runtime"
install -m 0644 -- tests/sandbox/{probe,python_socket_probe}.py runner/ipc.py runner/sandbox/gvisor_lifecycle.py "$lab/"
readlink /proc/self/ns/net > "$lab/host-net.txt"
/usr/bin/python3 -I -B "$lab/python_socket_probe.py" --stage-image
if [[ ${1:-} == --restart ]]; then
  state_name="omnichat-gvisor-restart-${lab##*.}"
  [[ $state_name =~ ^omnichat-gvisor-restart-[A-Za-z0-9]{6}$ ]]
  test ! -e "/var/lib/$state_name"
  test ! -L "/var/lib/$state_name"
  mkdir -p "$lab/restart-src/runner"
  cp runner/{__init__,ipc,recovery}.py "$lab/restart-src/runner/"
  cp tests/sandbox/gvisor_restart_recover.py "$lab/restart-src/"
  /usr/bin/python3 -I -B -m zipapp "$lab/restart-src" --main gvisor_restart_recover:main \
    --output "$lab/restart-recovery.pyz"
  service_options=(-p "StateDirectory=$state_name" -p StateDirectoryMode=0700 \
    -p RestartForceExitStatus=73 -p RestartSec=1s -p StartLimitIntervalSec=60s -p StartLimitBurst=2)
elif [[ ${1:-} == --handoff ]]; then
  handoff=${OMNICHAT_PROBE_HANDOFF:?Use the handoff smoke wrapper}
  [[ $handoff =~ ^/run/omnichat-runner-handoff\.[A-Za-z0-9]{6}$ ]]
  status_dir="omnichat-runner-smoke-${handoff##*.}"
  service_options=(--setenv="OMNICHAT_PROBE_HANDOFF=$handoff" \
    -p "InaccessiblePaths=/var/lib/$status_dir /run/$status_dir")
fi
setfacl -Rm u:omnichat-runner:rX -- "$lab"
setfacl -m u:omnichat-runner:rwx -- "$lab/wire"

mkdir -p work/gvisor-probe-logs
log=$(mktemp work/gvisor-probe-logs/dc2-python-socket.XXXXXX.log)
{
  printf 'Commit %s\n' "$(git rev-parse HEAD)"
  source_status=$(git status --porcelain=v1 -- runner/{ipc,recovery}.py runner/sandbox/gvisor_lifecycle.py \
    tests/sandbox/{probe,python_socket_probe,gvisor_restart_recover}.py tests/sandbox/run-python-socket-probe.sh)
  printf 'Probe source status\n%s\n' "${source_status:-(clean)}"
  sha256sum "$lab"/{probe.py,python_socket_probe.py,ipc.py,gvisor_lifecycle.py,python-sha256.json}
  if [[ -n $state_name ]]; then
    sha256sum "$lab"/restart-recovery.pyz "$lab"/restart-src/{gvisor_restart_recover.py,runner/*.py}
  fi
  printf 'Python rootfs manifest\n'
  cat -- "$lab/python-sha256.json"
} | tee "$log"
printf 'Log: %s/%s\n' "$PWD" "$log"
if (( external )); then
  printf 'OMNICHAT_PYTHON_PROBE_SOCKET=%s/wire/fixture.sock\n' "$lab" | tee -a "$log"
fi
sudo -v
if [[ -n $state_name ]]; then
  test ! -e "/var/lib/$state_name"
  test ! -L "/var/lib/$state_name"
  test "$(systemctl show -p LoadState --value "$unit")" = not-found
  attempted=1
fi
sudo -n systemd-run --unit="$unit" --wait --pipe --collect \
  --uid=omnichat-runner --gid=omnichat-runner \
  -p PrivateNetwork=yes -p Delegate=yes -p DelegateSubgroup=launcher \
  -p MemoryMax=384M -p MemorySwapMax=0 -p TasksMax=128 \
  -p CPUQuota=50% -p CPUQuotaPeriodSec=100ms -p "RuntimeMaxSec=$runtime_limit" \
  -p KillMode=control-group -p TimeoutStopSec=3s \
  "${service_options[@]}" \
  /usr/bin/python3 -I -B "$lab/python_socket_probe.py" --serve "$@" </dev/null >>"$log" 2>&1 &
unit_job=$!
client_status=0
if (( ! external )) && [[ ${1:-} != --restart && ${1:-} != --handoff ]]; then
  /usr/bin/python3 -I -B "$lab/python_socket_probe.py" --client "$@" >>"$log" 2>&1 || client_status=$?
fi
unit_status=0
wait "$unit_job" || unit_status=$?
cat -- "$log"
test "$client_status" -eq 0
test "$unit_status" -eq 0
if [[ -n $state_name ]]; then
  rg -q '^PASS verified the live gVisor guest before crashing the launcher$' "$log"
  rg -q '^PASS restart removed the old gVisor cgroup and bundle, and recorded the run settled$' "$log"
elif [[ ${1:-} == --handoff ]]; then
  rg -q '^PASS gVisor returned 385 and published settlement after cleanup$' "$log"
elif [[ ${1:-} == --external-client ]]; then
  rg -Fxq 'PASS sent 385 to the external client' "$log"
elif [[ ${1:-} == --external-hold ]]; then
  rg -Fxq 'PASS fixed guest is ready for the external cancellation check' "$log"
  rg -Fxq 'alpha: client disconnected. Fixture teardown confirmed.' "$log"
fi
