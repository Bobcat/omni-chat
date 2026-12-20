#!/usr/bin/python3 -I
"""Keep the OmniChat SSH forward closed until its dedicated server session is protected."""

from contextlib import closing
import json
import os
from pathlib import Path
import pwd
import re
import resource
import secrets
import select
import socket
import struct
import subprocess
import sys
import time

DIRECTORY = Path(__file__).resolve().parent
CONFIG = json.loads((DIRECTORY / "route.json").read_text())
SOCKET = "/run/omni-chat-route.sock"
PROOF = Path("/run/omni-chat-route/ready")
MASKS = ("hibernate", "hybrid-sleep", "suspend-then-hibernate")


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def no_hibernation():
    return all(os.readlink(f"/etc/systemd/system/{name}.target") == "/dev/null" for name in MASKS)


def protected(scope, pids):
    if (scope / "memory.swap.max").read_text().strip() != "0":
        return False
    members = set((scope / "cgroup.procs").read_text().split())
    for pid in pids:
        path = Path("/proc", pid)
        if (pid not in members or int((path / "coredump_filter").read_text(), 16)
                or not re.search(r"^Max core file size\s+0\s+0\s", (path / "limits").read_text(), re.M)):
            return False
    return bool(pids)


def sockets(kind, selector):
    return subprocess.check_output(
        ["/usr/bin/ss", "-Hnpt" + kind, selector], text=True, timeout=CONFIG["timeout_s"],
    ).splitlines()


def tunnel_peer(pid):
    source, target = CONFIG["dc1"], CONFIG["dc2"]
    endpoints = sockets("", f"( src {source} and dst {target} and dport = :22 )")
    [line] = [row for row in endpoints if f"pid={pid}," in row]
    return int(line.split()[3].rsplit(":", 1)[1])


def ssh_session(channel):
    # The kernel identifies the caller. Never take a PID, path or command from the socket.
    pid, uid, _ = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    require(uid == pwd.getpwnam(CONFIG["user"]).pw_uid, "Unexpected local user")
    group = Path(f"/proc/{pid}/cgroup").read_text().strip()
    require(re.fullmatch(rf"0::/user.slice/user-{uid}\.slice/session-[0-9]+\.scope", group),
            "Expected a dedicated login session")
    scope = Path("/sys/fs/cgroup" + group[3:])
    members = set((scope / "cgroup.procs").read_text().split())
    pair = members - {str(pid)}
    require(str(pid) in members and len(pair) == 2, "Unexpected SSH session members")
    for member in pair:
        require(os.readlink(f"/proc/{member}/exe") == "/usr/sbin/sshd", "Unexpected session program")
    rows = sockets("", f"( src {CONFIG['dc2']} and sport = :22 and dst {CONFIG['dc1']} )")
    [line] = [row for row in rows if any(f"pid={member}," in row for member in pair)]
    port = int(line.split()[4].rsplit(":", 1)[1])
    # Tighten only this session. Its cgroup disappears with the connection.
    (scope / "memory.swap.max").write_text("0\n")
    for member in members:
        require(member in (scope / "cgroup.procs").read_text().split(), "SSH session changed")
        resource.prlimit(int(member), resource.RLIMIT_CORE, (0, 0))
        Path(f"/proc/{member}/coredump_filter").write_text("0\n")
    require(protected(scope, members), "SSH session is unprotected")
    return scope, members, port


def attest(channel):
    channel.settimeout(CONFIG["timeout_s"])
    scope, members, port = ssh_session(channel)
    generation = secrets.token_hex(16)
    channel.sendall(f"{port}\n".encode())
    try:
        while status := channel.recv(1):
            require(status in (b"0", b"1"), "Invalid route state")
            require(protected(scope, members), "SSH session changed")
            if status == b"1" and no_hibernation():
                now = time.clock_gettime(time.CLOCK_BOOTTIME)
                pending = PROOF.with_suffix(".pending")
                pending.write_text(f"{CONFIG['origin']} {generation} {now}\n")
                pending.chmod(0o644)
                pending.replace(PROOF)
            else:
                PROOF.unlink(missing_ok=True)
                generation = secrets.token_hex(16)
            channel.sendall(b"+")
    finally:
        PROOF.unlink(missing_ok=True)


def relay():
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(CONFIG["timeout_s"])
        channel.connect(SOCKET)
        with channel.makefile("rb", buffering=0) as response:
            os.write(1, response.readline(12))
            while select.select([0], [], [], CONFIG["timeout_s"])[0]:
                status = os.read(0, 1)
                if not status:
                    return
                channel.sendall(status)
                require(response.read(1) == b"+", "Route verification stopped")
                os.write(1, b"+")


def client_protected(pid):
    group = Path("/proc/self/cgroup").read_text().strip()
    if not group.startswith("0::/") or ".." in Path(group[3:]).parts:
        return False
    return protected(Path("/sys/fs/cgroup" + group[3:]), [str(pid)])


def cloudflare_ready():
    import yaml

    scope = Path("/sys/fs/cgroup/system.slice/cloudflared.service")
    [pid] = (scope / "cgroup.procs").read_text().split()
    if not protected(scope, [pid]) or not no_hibernation():
        return False
    config = Path("/etc/cloudflared/config.yml")
    command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    if os.fsencode(config) not in command or any(b"loglevel" in arg or b"logfile" in arg for arg in command):
        return False
    deadline = time.monotonic() + CONFIG["interval_s"]
    unit = subprocess.check_output(
        ["/usr/bin/systemctl", "show", "cloudflared.service",
         "-p", "Environment", "-p", "EnvironmentFiles", "-p", "PassEnvironment"],
        text=True, timeout=CONFIG["interval_s"],
    )
    if not re.search(r"^Environment=", unit, re.M) or re.search(r"^(EnvironmentFiles|PassEnvironment)=.+", unit, re.M):
        return False
    manager = subprocess.check_output(
        ["/usr/bin/systemctl", "show-environment"], text=True, timeout=deadline - time.monotonic(),
    )
    if any(re.search(r"TUNNEL_[A-Z0-9_]*LOG", source) for source in (unit, manager)):
        return False
    tunnel = yaml.safe_load(config.read_text())
    ingress = [item for item in tunnel["ingress"] if item.get("hostname") == CONFIG["origin"].removeprefix("https://")]
    return (len(ingress) == 1 and ingress[0].get("service") == f"http://127.0.0.1:{CONFIG['port']}"
            and not any(key in tunnel for key in ("logfile", "loglevel", "transport-loglevel")))


def forward(*, check=False):
    control = os.environ["RUNTIME_DIRECTORY"] + "/master"
    port_number = CONFIG["test_port" if check else "port"]
    listen = f"127.0.0.1:{port_number}"
    destination = f"{listen}:127.0.0.1:{CONFIG['app_port']}"
    ssh = ["/usr/bin/ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
           "-oExitOnForwardFailure=yes", "-oControlPersist=no",
           "-oForwardAgent=no", "-oForwardX11=no", "-S", control]
    peer = CONFIG["peer"]
    with subprocess.Popen([*ssh, "-oClearAllForwardings=yes", "-M", "-T", peer, f"exec {DIRECTORY}/route.py relay"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as client:
        try:
            require(select.select([client.stdout], [], [], CONFIG["timeout_s"])[0], "SSH startup timed out")
            reply = client.stdout.readline(12)
            require(reply.strip().isdigit(), "SSH session verification failed")
            port = int(reply)
            require(tunnel_peer(client.pid) == port, "Server checked a different SSH connection")
            # The control command must not request additional forwards from the user's SSH config.
            subprocess.run([*ssh, "-F", "/dev/null", "-O", "forward", "-L", destination, peer],
                           check=True, timeout=CONFIG["timeout_s"])
            previous = None
            while True:
                [listener] = sockets("l", f"( sport = :{port_number} )")
                require(listener.split()[3] == listen
                        and f"pid={client.pid}," in listener and tunnel_peer(client.pid) == port,
                        "Unexpected listener or SSH connection")
                try:
                    ready = client_protected(client.pid) and cloudflare_ready()
                except Exception:
                    # A failed dc1 check withdraws the proof. Keep the verified SSH transport up.
                    ready = False
                if ready != previous:
                    print("dc1 Temporary Chat checks " + ("passed" if ready else "failed"), flush=True)
                    previous = ready
                client.stdin.write(b"1" if ready and not check else b"0")
                require(select.select([client.stdout], [], [], CONFIG["timeout_s"])[0]
                        and client.stdout.read(1) == b"+", "Missing route acknowledgement")
                if check:
                    require(ready, "dc1 SSH client or Cloudflare route is not protected")
                    print("PASS protected SSH session, exact peer, loopback listener and Cloudflare route")
                    return
                time.sleep(CONFIG["interval_s"])
        finally:
            client.terminate()


if __name__ == "__main__":
    if sys.argv[1:] == ["attest"]:
        with closing(socket.socket(fileno=0)) as incoming:
            attest(incoming)
    elif sys.argv[1:] == ["relay"]:
        relay()
    elif sys.argv[1:] in (["forward"], ["check"]):
        forward(check=sys.argv[1] == "check")
    else:
        raise SystemExit("Expected attest, relay, check or forward")
