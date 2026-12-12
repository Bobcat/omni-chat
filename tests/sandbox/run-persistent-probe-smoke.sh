#!/usr/bin/env bash
set -euo pipefail
umask 022

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
if [[ $# -ne 1 && ( $# -ne 2 || ( ${2:-} != --identity-only && ${2:-} != --pilot ) ) && ( $# -ne 3 || ${2:-} != --mp3 ) ]]; then
  printf 'Usage: %s <staged-runtime> [--identity-only | --pilot | --mp3 <pinned-ffprobe>]\n' "$0" >&2
  exit 2
fi
runtime=$1
identity_only=
pilot=
if [[ ${2:-} == --identity-only ]]; then identity_only=--identity-only; fi
if [[ ${2:-} == --pilot ]]; then pilot=1; fi
mp3=${3:-}
test "$(id -u)" -ne 0
test "$(id -Gn omnichat-runner)" = omnichat-runner
test "$(id -Gn omnichat-status)" = omnichat-status
test "$(id -u)" -ne "$(id -u omnichat-runner)"
test "$(id -u)" -ne "$(id -u omnichat-status)"
launcher=omnichat-launcher.service
status=omnichat-probe-status.service
state=/var/lib/omnichat-launcher
for unit in "$launcher" "$status"; do
  test "$(systemctl show -p LoadState --value "$unit")" = not-found
done
test ! -e "$state"
test ! -L "$state"
stage=$(mktemp -d /tmp/omnichat-persistent-smoke.XXXXXX)
assets=
created=0
launcher_started=0
status_started=0
client=
since=

cleanup() {
  if [[ -n $client ]]; then
    kill "$client" 2>/dev/null || true
    wait "$client" 2>/dev/null || true
  fi
  if (( status_started )); then
    stop_ours "$status" "$assets/status.pyz" || return 1
  fi
  if (( launcher_started )); then
    stop_ours "$launcher" "$assets/launcher.pyz" || return 1
  fi
  if (( created )); then sudo -n rm -rf --one-file-system -- "$state" || return 1; fi
  if [[ $assets =~ ^/usr/local/lib/omnichat-persistent-assets\.[A-Za-z0-9]{6}$ ]]; then
    sudo -n rm -rf --one-file-system -- "$assets" || return 1
  fi
  rm -rf -- "$stage"
}

stop_ours() {
  if test "$(systemctl show -p LoadState --value "$1")" = not-found; then return; fi
  if [[ $(systemctl show -p ExecStart --value "$1") != *" $2"* ]]; then
    printf 'Refusing to stop another unit or remove its files.\n' >&2
    return 1
  fi
  journalctl -u "$1" --since "@$since" --no-pager -o cat >>"$log" || true
  sudo -n systemctl stop "$1"
}
trap 'cleanup || exit 1' EXIT

mkdir -p "$stage/src/runner/"{profiles,sandbox} "$stage/status-src/runner" "$stage/assets" work/gvisor-probe-logs
log=$(mktemp work/gvisor-probe-logs/dc2-persistent-probe.XXXXXX.log)
printf 'Log: %s/%s\n' "$PWD" "$log"
{
  printf 'Browser smoke directory: %s\n' "$stage"
  printf 'Commit '
  git rev-parse HEAD
  printf 'Tracked working tree status\n'
  git status --short --untracked-files=no
  sha256sum app/main.py app/upstreams/runner/{client,ipc}.py tests/sandbox/python_fixture_client.py \
    tests/sandbox/persistent_probe_smoke.py tests/sandbox/run-persistent-probe-smoke.sh
  if [[ -n $mp3 ]]; then
    sha256sum app/conversation/transcription.py tests/sandbox/mp3_upload_smoke.py
  fi
  if [[ -n $pilot ]]; then
    sha256sum tests/sandbox/python_pilot_smoke.py
  fi
} >>"$log"
cp runner/{__init__,ipc,launcher,recovery,status}.py "$stage/src/runner/"
cp runner/profiles/{__init__,csv,mp3,python}.py "$stage/src/runner/profiles/"
cp runner/sandbox/{__init__,bundle,gvisor_lifecycle,nested_runtime}.py "$stage/src/runner/sandbox/"
cp runner/{__init__,ipc,recovery,status}.py "$stage/status-src/runner/"
/usr/bin/python3 -m zipapp "$stage/src" --main runner.launcher:main --output "$stage/assets/launcher.pyz"
/usr/bin/python3 -m zipapp "$stage/status-src" --main runner.status:main --output "$stage/assets/status.pyz"
cp tests/sandbox/runtime_identity.py "$stage/src/"
sha256sum "$stage/src/runtime_identity.py" >>"$log"
/usr/bin/python3 -m zipapp "$stage/src" --main runtime_identity:main --output "$stage/assets/identity.pyz"
readlink /proc/self/ns/net > "$stage/assets/host-net.txt"
.venv/bin/python -B - "$runtime" "$stage/assets" "$mp3" <<'PY'
import hashlib
from pathlib import Path
import shutil
import sys

from runner.profiles.mp3 import FFPROBE_SHA256
from runner.sandbox.bundle import IMAGE_HASHES, RUNTIME_HASHES

runtime, target = map(Path, sys.argv[1:3])
for source, name, pins, mode in ((runtime, "runtime", RUNTIME_HASHES, 0o555),
                                 (Path("/"), "image", IMAGE_HASHES, 0o444)):
    for relative, expected in pins.items():
        dest = target / name / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, dest)
        with dest.open("rb") as asset:
            if hashlib.file_digest(asset, "sha256").hexdigest() != expected:
                raise SystemExit(f"Incorrect pinned asset: {name}/{relative}")
        dest.chmod(mode)
if sys.argv[3]:
    dest = target / "ffprobe"
    shutil.copyfile(sys.argv[3], dest)
    with dest.open("rb") as asset:
        if hashlib.file_digest(asset, "sha256").hexdigest() != FFPROBE_SHA256:
            raise SystemExit("Incorrect pinned ffprobe asset")
    dest.chmod(0o444)
PY
sha256sum "$stage/src"/runner/{,profiles/,sandbox/}*.py "$stage/assets"/*.pyz >>"$log"
if [[ -n $mp3 ]]; then sha256sum "$stage/assets/ffprobe" >>"$log"; fi

sudo -v
# Keep /run noexec. Use a disposable sibling of the deployed code directory.
assets=$(sudo -n mktemp -d /usr/local/lib/omnichat-persistent-assets.XXXXXX)
[[ $assets =~ ^/usr/local/lib/omnichat-persistent-assets\.[A-Za-z0-9]{6}$ ]]
# Keep the prepared runtime execute bits, but not the staging user's ownership.
sudo -n cp -R --preserve=mode --no-preserve=ownership "$stage/assets/." "$assets"
sudo -n chmod 0755 "$assets"
sudo -n mkdir -m 0700 "$state"
created=1
sudo -n chown omnichat-runner:omnichat-runner "$state"
sudo -n install -d -m 0700 -o omnichat-runner -g omnichat-runner -- "$state/settled"
sudo -n setfacl -m u:omnichat-status:--x -- "$state/settled"

since=$(date +%s)
launcher_started=1
launcher_env=()
if [[ -n $mp3 ]]; then launcher_env+=(--setenv=OMNICHAT_MP3_INSPECTION=1); fi
if [[ -n $pilot ]]; then launcher_env+=(--setenv=OMNICHAT_RUN_PYTHON=1); fi
sudo -n systemd-run --unit="$launcher" --no-block --collect --uid=omnichat-runner --gid=omnichat-runner \
  --setenv="OMNICHAT_RUNNER_APP_UID=$(id -u)" --setenv="OMNICHAT_FIXED_PROFILE_DIR=$assets" \
  "${launcher_env[@]}" \
  -p StateDirectory=omnichat-launcher -p StateDirectoryMode=0700 \
  -p RuntimeDirectory=omnichat-launcher -p RuntimeDirectoryMode=0700 -p UMask=0077 \
  -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectHome=yes -p ProtectSystem=strict \
  -p Delegate=yes -p DelegateSubgroup=launcher -p MemoryMax=384M -p MemorySwapMax=0 \
  -p TasksMax=128 -p CPUQuota=50% -p CPUQuotaPeriodSec=100ms \
  -p KillMode=control-group -p TimeoutStopSec=5s -p Restart=on-failure -p RestartSec=2s -p RuntimeMaxSec=100s \
  /usr/bin/python3 -I -B "$assets/launcher.pyz" >>"$log" 2>&1
status_started=1
sudo -n systemd-run --unit="$status" --no-block --collect --uid=omnichat-status --gid=omnichat-status \
  --setenv="OMNICHAT_RUNNER_APP_UID=$(id -u)" \
  -p RuntimeDirectory=omnichat-probe-status -p RuntimeDirectoryMode=0700 -p UMask=0077 \
  -p "BindReadOnlyPaths=$state/settled:/run/omnichat-probe-status/receipts" \
  -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectHome=yes -p ProtectSystem=strict \
  -p NoNewPrivileges=yes -p RestrictAddressFamilies=AF_UNIX \
  -p MemoryMax=64M -p MemorySwapMax=0 -p TasksMax=8 -p CPUQuota=10% -p RuntimeMaxSec=100s \
  /usr/bin/python3 -I -B "$assets/status.pyz" >>"$log" 2>&1

if [[ -n $pilot ]]; then
  if ! .venv/bin/python -B -m tests.sandbox.python_pilot_smoke "$assets/identity.pyz" >>"$log" 2>&1; then
    tail -n 25 "$log" >&2
    exit 1
  fi
  remaining=$(sudo -n find "$state/runs" "$state/pending" "$state/pending-mp3" -mindepth 1 -maxdepth 1 -print -quit)
  test -z "$remaining"
  printf 'PASS no pilot jobs or staging remain\n' >>"$log"
  tail -n 12 "$log"
  exit 0
fi

if [[ -n $mp3 ]]; then
  if ! .venv/bin/python -B -m tests.sandbox.mp3_upload_smoke "$stage" "$since" >>"$log" 2>&1; then
    tail -n 25 "$log" >&2
    exit 1
  fi
  remaining=$(sudo -n find "$state/runs" "$state/pending" "$state/pending-mp3" -mindepth 1 -maxdepth 1 -print -quit)
  test -z "$remaining"
  receipts=$(sudo -n find "$state/settled" -mindepth 1 -maxdepth 1 -printf '.')
  test "$receipts" = .
  printf 'PASS staging is empty and only the fixed Python receipt remains\n' >>"$log"
  tail -n 10 "$log"
  exit 0
fi

.venv/bin/python -B -m tests.sandbox.persistent_probe_smoke "$stage" "$assets/identity.pyz" "$identity_only" >>"$log" 2>&1 &
client=$!
for attempt in {1..300}; do
  if ! kill -0 "$client" 2>/dev/null; then break; fi
  if [[ -f $stage/crash-ready ]]; then
    [[ $(systemctl show -p ExecStart --value "$launcher") == *" $assets/launcher.pyz"* ]]
    test "$(systemctl show -p StateDirectory --value "$launcher")" = omnichat-launcher
    sudo -n systemctl kill --kill-whom=main --signal=KILL "$launcher"
    break
  fi
  sleep .1
done
result=0
wait "$client" || result=$?
client=
if (( result )); then
  journalctl -u "$launcher" -u "$status" --since "@$since" --no-pager -o cat | tail -n 40 >&2
fi
tail -n 25 "$log"
test "$result" -eq 0
rg -Fxq 'PASS recorded separate Sentry and gofer host identities' "$log"
if [[ -n $identity_only ]]; then
  rg -Fxq 'PASS cancelled job settled through the separate status service' "$log"
  exit 0
fi
rg -Fxq 'PASS live job recovered after launcher crash, then a new job returned 385' "$log"
if [[ -f $stage/ui-requested ]]; then
  touch -- "$stage/ui-ready"
  for attempt in {1..400}; do
    if [[ -f $stage/ui-finished ]]; then break; fi
    sleep .1
  done
  if [[ ! -f $stage/ui-finished || ! -f $stage/ui-passed || ! -s $stage/ui-events.json ]]; then
    printf 'The runner passed. The requested browser check did not confirm success.\n' | tee -a "$log" >&2
    exit 1
  fi
  install -m 0600 -- "$stage/ui-events.json" "${log%.log}.ui-events.json"
fi
