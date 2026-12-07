#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
runtime=${1:?Pass the already staged gVisor runtime directory}
test "$#" -eq 1
test "$(id -u)" -ne 0
test "$(id -Gn omnichat-runner)" = omnichat-runner
test "$(systemctl show -p LoadState --value omnichat-gvisor-probe.service)" = not-found

lab=$(mktemp -d /tmp/omnichat-python-socket.XXXXXX)
trap 'rm -rf -- "$lab"' EXIT
mkdir -m 0700 -- "$lab/wire"
cp -a -- "$runtime" "$lab/runtime"
install -m 0644 -- tests/sandbox/{probe,python_socket_probe}.py runner/fixture_ipc.py "$lab/"
readlink /proc/self/ns/net > "$lab/host-net.txt"
/usr/bin/python3 -I -B "$lab/python_socket_probe.py" --stage-image
setfacl -Rm u:omnichat-runner:rX -- "$lab"
setfacl -m u:omnichat-runner:rwx -- "$lab/wire"

mkdir -p work/gvisor-probe-logs
log=$(mktemp work/gvisor-probe-logs/dc2-python-socket.XXXXXX.log)
{
  printf 'Commit %s\n' "$(git rev-parse HEAD)"
  source_status=$(git status --porcelain=v1 -- runner/fixture_ipc.py \
    tests/sandbox/{probe,python_socket_probe}.py tests/sandbox/run-python-socket-probe.sh)
  printf 'Probe source status\n%s\n' "${source_status:-(clean)}"
  sha256sum "$lab"/{probe.py,python_socket_probe.py,fixture_ipc.py,python-sha256.json}
  printf 'Python rootfs manifest\n'
  cat -- "$lab/python-sha256.json"
} | tee "$log"
printf 'Log: %s/%s\n' "$PWD" "$log"
sudo -v
sudo -n systemd-run --unit=omnichat-gvisor-probe --wait --pipe --collect \
  --uid=omnichat-runner --gid=omnichat-runner \
  -p PrivateNetwork=yes -p Delegate=yes -p DelegateSubgroup=launcher \
  -p MemoryMax=384M -p MemorySwapMax=0 -p TasksMax=128 \
  -p CPUQuota=50% -p CPUQuotaPeriodSec=100ms -p RuntimeMaxSec=55s \
  -p KillMode=control-group -p TimeoutStopSec=3s \
  /usr/bin/python3 -I -B "$lab/python_socket_probe.py" --serve </dev/null >>"$log" 2>&1 &
unit_job=$!
client_status=0
/usr/bin/python3 -I -B "$lab/python_socket_probe.py" --client >>"$log" 2>&1 || client_status=$?
unit_status=0
wait "$unit_job" || unit_status=$?
cat -- "$log"
test "$client_status" -eq 0 && test "$unit_status" -eq 0
