"""One bounded request to an isolated, socket-activated web-fetch worker."""

import asyncio
import grp
from ipaddress import IPv4Address
from pathlib import Path
import re
import stat

from app.upstreams import ipc


SOCKET = Path("/run/web-fetch/request.sock")
MAX_BYTES = 8 * 1024**2
MAX_TEXT = 8000
REFUSALS = {"blocked", "policy", "deadline", "transport", "url", "redirect", "downgrade",
            "http", "encoding", "headers", "size", "empty", "use_bytes"}


def verify_socket():
    group = grp.getgrnam("web-fetch-client").gr_gid
    for path, mode in ((SOCKET.parent, stat.S_IFDIR | 0o750), (SOCKET, stat.S_IFSOCK | 0o660)):
        info = path.lstat()
        if (info.st_uid, info.st_gid, info.st_mode) != (0, group, mode):
            raise PermissionError


def checked_header(header, fetch_id, save):
    status, size, hops = header["status"], header["size"], header["hops"]
    title = header.get("title", "")
    if (header.keys() - {"v", "fetch_id", "size", "status", "hops", "media_type", "truncated", "title"}
            or type(header["v"]) is not int or header["v"] != 1 or header["fetch_id"] != fetch_id
            or type(size) is not int or not 0 <= size <= (MAX_BYTES if save else 4 * MAX_TEXT)
            or not isinstance(hops, list) or len(hops) > 4
            or ("media_type" in header and
                not re.fullmatch(r"[\w.+-]{1,60}/[\w.+-]{1,80}", header["media_type"], re.ASCII))
            or type(header.get("truncated", False)) is not bool
            or not isinstance(title, str) or len(title) > 200):
        raise ValueError
    title.encode()  # Reject unpaired surrogates before storage.
    for hop in hops:
        if (not isinstance(hop, dict) or hop.keys() - {"host", "scheme", "peer", "status"}
                or not re.fullmatch(r"[a-z0-9.-]{1,253}", hop["host"]) or hop["scheme"] not in ("http", "https")
                or ("peer" in hop) != ("status" in hop)):
            raise ValueError
        if "peer" in hop:
            if (not isinstance(hop["peer"], str) or type(hop["status"]) is not int
                    or not 100 <= hop["status"] <= 599):
                raise ValueError
            IPv4Address(hop["peer"])
    if status == "ok":
        if (not hops or hops[-1].get("status") != 200 or "media_type" not in header
                or any(h.get("status") not in (301, 302, 303, 307, 308) for h in hops[:-1])
                or ("truncated" in header) == save):
            raise ValueError
    elif status not in REFUSALS or size:
        raise ValueError
    return size


class FetchClient:
    def __init__(self):
        self.active = []

    async def get(self, owner, url, save, fetch_id):
        if self.active.count(owner) >= 2 or len(self.active) >= 4:
            raise BlockingIOError
        self.active.append(owner)
        try:
            verify_socket()
            request = {"v": 1, "fetch_id": fetch_id, "url": url, "mode": "bytes" if save else "text"}
            # Allow for worker startup and delivery around its ten-second HTTP deadline.
            async with asyncio.timeout(12), ipc.connect(SOCKET, uid=0, pid=1) as peer:
                await ipc.send(peer, request, max_bytes=8192)
                header = await ipc.receive(peer, max_bytes=8192)
                body = await ipc.read_exact(peer, checked_header(header, fetch_id, save))
                if await asyncio.get_running_loop().sock_recv(peer, 1):
                    raise ValueError
                if not save and header["status"] == "ok":
                    body = body.decode()
                    if len(body) > MAX_TEXT or not body.strip():
                        raise ValueError
                return header, body
        except (KeyError, TypeError, RecursionError) as exc:
            raise ValueError from exc
        finally:
            self.active.remove(owner)
