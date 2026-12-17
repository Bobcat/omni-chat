#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
if [[ $# -ne 1 && ( $# -ne 3 || ( ${2:-} != --mp3 && ${2:-} != --pilot ) || -z ${3:-} ) ]]; then
  printf 'Usage: %s <staged-runtime> [--mp3 <pinned-ffprobe> | --pilot <python-libs.tar>]\n' "$0" >&2
  exit 2
fi
test "$(id -u)" -ne 0
runtime=$1
mp3=
pilot=
unit_memory=384M
unit_cpu=50%
if [[ ${2:-} == --mp3 ]]; then mp3=$3; fi
if [[ ${2:-} == --pilot ]]; then
  pilot=$3
  unit_memory=3G
  unit_cpu=225%
fi
umask 022
# The worker mounts over /tmp in its private namespace, not over these assets.
probe_stage=$(mktemp -d /var/tmp/omnichat-subuid-runtime.XXXXXX)
trap 'rm -rf -- "$probe_stage"' EXIT
chmod 0755 "$probe_stage"
mkdir -p "$probe_stage/src/runner/"{profiles,sandbox} "$probe_stage/assets"
cp runner/{__init__,ipc,launcher,recovery}.py "$probe_stage/src/runner/"
cp runner/profiles/{__init__,mp3,python}.py "$probe_stage/src/runner/profiles/"
cp runner/sandbox/{__init__,bundle,gvisor_lifecycle,nested_runtime}.py "$probe_stage/src/runner/sandbox/"
cp tests/sandbox/runtime_identity.py "$probe_stage/src/"
cp tests/sandbox/nested_runtime_identity_check.py "$probe_stage/src/"
/usr/bin/python3 -m zipapp "$probe_stage/src" --main nested_runtime_identity_check:main --output "$probe_stage/check.pyz"
chmod 0444 "$probe_stage/check.pyz"
.venv/bin/python -B - "$probe_stage/assets" "$runtime" "$mp3" "$pilot" <<'PY'
from pathlib import Path
import hashlib
import shutil
import sys
from runner.build_python_image import verify_system_packages
from runner.profiles.mp3 import FFPROBE_SHA256
from runner.sandbox.bundle import BASH_IMAGE_HASHES, IMAGE_HASHES, PYTHON_LIBS_NAME, PYTHON_LIBS_SHA256, RUNTIME_HASHES

assets = Path(sys.argv[1])
mp3, pilot = sys.argv[3:5]
if pilot:
    verify_system_packages()
    archive_path = assets / PYTHON_LIBS_NAME
    shutil.copyfile(pilot, archive_path)
    with archive_path.open("rb") as archive:
        if hashlib.file_digest(archive, "sha256").hexdigest() != PYTHON_LIBS_SHA256:
            raise SystemExit("Incorrect pinned Python library archive")
    archive_path.chmod(0o444)
for origin, kind, pins, mode in (
    (Path(sys.argv[2]), "runtime", RUNTIME_HASHES, 0o555),
    (Path("/"), "image", IMAGE_HASHES | BASH_IMAGE_HASHES if pilot else IMAGE_HASHES, 0o444),
    (Path(mp3).parent, ".", {Path(mp3).name: FFPROBE_SHA256} if mp3 else {}, 0o444),
):
    for name, digest in pins.items():
        path = assets / kind / ("ffprobe" if kind == "." else name)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin / name, path)
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise SystemExit(f"Incorrect pinned asset: {kind}/{name}")
        path.chmod(mode)
PY
test "$(systemctl --user show -p LoadState --value omnichat-subuid-runtime-check.service)" = not-found
printf 'Commit '
git rev-parse HEAD
printf 'Tracked working tree status\n'
git status --short --untracked-files=no
sha256sum tests/sandbox/nested_runtime_identity_check.py tests/sandbox/run-nested-runtime-identity-check.sh \
  tests/sandbox/runtime_identity.py runner/sandbox/{bundle,gvisor_lifecycle,nested_runtime}.py \
  runner/profiles/python.py "$probe_stage/check.pyz"
if [[ -n $mp3 ]]; then sha256sum "$probe_stage/assets/ffprobe" runner/profiles/mp3.py; fi
if [[ -n $pilot ]]; then sha256sum "$probe_stage/assets/python-libs.tar"; fi
systemd-run --user --unit=omnichat-subuid-runtime-check --wait --pipe --collect \
  -p Delegate=yes -p DelegateSubgroup=launcher -p "MemoryMax=$unit_memory" -p MemorySwapMax=0 \
  -p TasksMax=128 -p "CPUQuota=$unit_cpu" -p CPUQuotaPeriodSec=100ms -p RuntimeMaxSec=45s -p UMask=0077 \
  -p "WorkingDirectory=$probe_stage" /usr/bin/python3 -I -B "$probe_stage/check.pyz" control </dev/null
