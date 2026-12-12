"""Verify pinned runtime assets and prepare OCI bundles for sandbox jobs."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat


RUNTIME_HASHES = {
    "runsc": "dd4eb307fa9af2954ab8995fdbbfaa52b598b226f5ab30b2bcf33eaa37df58a2",
    "containerd-shim-runsc-v1": "e23567f7629a4fc29522bf7f3ba409f2ea975bbf18458af5c3f6fa6cdfebd6eb",
    "gvisor-bin/checkpointgofer": "c58ec98f1a5a9f553944e1ebe0343b0c0072c8ba3bf710488c4815fff2b95712",
    "gvisor-bin/gvisor-proc-umounter": "b3bbbaef5ddc62084e5febd19d3acca14f3d42b2a25d8552fb40def699467019",
    "gvisor-bin/gvisor_sentry": "68c68456240ae23d8a1ed8cfc38c2036974beab4ad72ee379000c6f0f60ce467",
    "gvisor-bin/gvisor-sentry-prewarmer": "f042cd65806680fd109d18d588c52a97c4f56eb4270d3b2033dce74e6049e672",
    "gvisor-bin/runsc-fd-parking": "03af90d07ea466c10ecc3e3ba839b2a59540959dd3286aea3886917cba850c11",
    "gvisor-bin/runsc-metric-server": "bc7fa9a2340c2727253830dcfbac8443dd91d0dfb900ba856c4b0ddf6eccf532",
    "gvisor-bin/runsc-netgofer": "6c6c315a300d6b0f45ea6878dfc99792d9bb7e90c9d48f4fedc28118f2773211",
}
IMAGE_HASHES = {
    "lib/x86_64-linux-gnu/libc.so.6": "097407f53c91508039447fce0de01efeb60360abaa6508a47ec9023ff1d63514",
    "lib/x86_64-linux-gnu/libexpat.so.1": "6bdc76c89ac6c39e0592f6597bc47413449ebedf9b66d05398b1e0855ab6f0ee",
    "lib/x86_64-linux-gnu/libm.so.6": "9f251faba7797b5ff70da47a84169d1d1d3f31516660f55cf301bb5647222416",
    "lib/x86_64-linux-gnu/libz.so.1": "f61677c7bdb7c2aa2a243ea781bfd16afcb361cede7b4ef76127a9d8eb9a5242",
    "lib64/ld-linux-x86-64.so.2": "bc3a160bc03c5b3d03f8eefada00cc99cb9dee5b0c1057565551b667e087df64",
    "usr/bin/python3.12": "6aadb2fdb67d93edade833a074619e6be6b060d25ef47b0cebb6f0aa952bd410",
    "usr/lib/python3.12/encodings/__init__.py": "78c4744d407690f321565488710b5aaf6486b5afa8d185637aa1e7633ab59cd8",
    "usr/lib/python3.12/encodings/aliases.py": "6fdcc49ba23a0203ae6cf28e608f8e6297d7c4d77d52e651db3cb49b9564c6d2",
    "usr/lib/python3.12/encodings/ascii.py": "578aa1173f7cc60dad2895071287fe6182bd14787b3fbf47a6c7983dfe3675e3",
    "usr/lib/python3.12/encodings/utf_8.py": "ba0cac060269583523ca9506473a755203037c57d466a11aa89a30a5f6756f3d",
    "usr/lib/python3.12/os.py": "316d1b7307fd851bded3423c9d437e0a383c725d993f0fcff2e8b749fe560b62",
}
_CHECK_GUEST = """\
import os

with open('/proc/gvisor/kernel_is_gvisor', 'rb'):
    pass
assert os.geteuid() == os.getegid() == 65534
assert not os.path.exists('/home') and not os.path.exists('/dev/nvidiactl')
with open('/proc/self/status') as status:
    assert int(next(line for line in status if line.startswith('CapEff:')).split()[1], 16) == 0
"""
GUEST = _CHECK_GUEST + """\
import time

print('ready', flush=True)
time.sleep(5)
print(sum(i * i for i in range(1, 11)))
"""
PYTHON_GUEST = _CHECK_GUEST + """\
with open('/code.py', encoding='utf-8') as script:
    exec(compile(script.read(), 'run_python', 'exec'), {'__name__': '__main__'})
"""


def trusted_file(path: Path) -> None:
    if not path.is_absolute():
        raise RuntimeError("Fixture profile must be an absolute root-owned path")
    for candidate in (path, *path.parents):
        info = candidate.lstat()
        expected = stat.S_ISREG if candidate == path else stat.S_ISDIR
        if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Fixture assets must be root-owned and not writable by the service")


def verify_assets(assets: Path) -> None:
    trusted_file(assets / "launcher.pyz")
    trusted_file(assets / "host-net.txt")
    for folder, pins in (("runtime", RUNTIME_HASHES), ("image", IMAGE_HASHES)):
        for name, digest in pins.items():
            path = assets / folder / name
            trusted_file(path)
            if folder == "runtime" and not os.access(path, os.X_OK, effective_ids=True):
                raise RuntimeError(f"Pinned fixture runtime is not executable: {name}")
            with path.open("rb") as asset:
                if hashlib.file_digest(asset, "sha256").hexdigest() != digest:
                    raise RuntimeError(f"Pinned fixture asset does not match: {folder}/{name}")


def runtime_command(assets: Path, work: Path, *, pilot: bool = False) -> list[str]:
    args = [str(assets / "runtime/runsc"), f"--root={work / 'state'}", "--network=none",
            "--platform=systrap", "--gvisor-marker-file", "--ignore-cgroups"]
    if pilot:
        args.append("--directfs=false")
    return args


def stage_bundle(assets: Path, work: Path, *, guest: str | None = None) -> None:
    root = work / "rootfs"
    for name in IMAGE_HASHES:
        source = assets / "image" / name
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o555 if name == "usr/bin/python3.12" or name.startswith("lib") else 0o444)
    for directory in ("proc", "tmp", "dev"):
        (root / directory).mkdir()
    script = root / "fixture.py"
    script.write_text(GUEST if guest is None else guest)
    script.chmod(0o444)
    for path in (root, *root.rglob("*")):
        if path.is_dir():
            path.chmod(0o755)
    config = {
        "ociVersion": "1.1.0",
        "root": {"path": "rootfs", "readonly": True},
        "process": {
            "terminal": False, "user": {"uid": 65534, "gid": 65534},
            "args": ["/usr/bin/python3.12", "-I", "-B", "-S", "/fixture.py"],
            "cwd": "/", "env": ["LC_ALL=C"], "noNewPrivileges": True,
            "capabilities": {key: [] for key in ("bounding", "effective", "inheritable", "permitted", "ambient")},
        },
        "mounts": [
            {"destination": "/proc", "type": "proc", "source": "proc", "options": ["nosuid", "nodev", "noexec"]},
            {"destination": "/tmp", "type": "tmpfs", "source": "tmpfs",
             "options": ["size=256k", "mode=1777", "nosuid", "nodev", "noexec"]},
        ],
        "linux": {"namespaces": [{"type": kind} for kind in ("pid", "network", "ipc", "uts", "mount")]},
    }
    (work / "config.json").write_text(json.dumps(config))
