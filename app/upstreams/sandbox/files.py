"""Bounded file records on the authenticated socket. File contents stay opaque."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import struct


MAX_BYTES = 64 * 1024**2
MAX_ENTRIES = 256
MAX_PATH = 1024
MAX_DEPTH = 16
# UTF-8 path length, data length (-1 for a directory), Unix mtime in ns.
HEADER = struct.Struct("!Hiq")
MAX_WIRE = MAX_BYTES + MAX_ENTRIES * (HEADER.size + MAX_PATH)
_FORBIDDEN = frozenset('\\<>%#?|*[];`')


def check_path(path: str) -> None:
    root, *parts = path.split("/")
    if (root not in ("input", "output") or not 1 <= len(parts) <= MAX_DEPTH
            or len(path.encode()) > MAX_PATH):
        raise ValueError("Invalid sandbox path")
    if not path.isprintable() or any(part in ("", ".", "..") for part in parts):
        raise ValueError("Use a printable name other than . or ..")
    if any(len(part.encode()) > 255 for part in parts):
        raise ValueError("Use at most 255 UTF-8 bytes per name.")
    if forbidden := _FORBIDDEN.intersection(path):
        raise ValueError("Remove " + " ".join(sorted(forbidden)) + " from the name.")


@dataclass(frozen=True)
class Entry:
    path: str
    data: bytes | None = field(repr=False)
    mtime_ns: int


def request_parts(entries: tuple[Entry, ...]) -> list[bytes]:
    parts = []
    total = 0
    seen = {"input": True, "output": True}
    if len(entries) > MAX_ENTRIES:
        raise ValueError("Too many sandbox entries")
    for entry in entries:
        path, data, stamp = entry.path, entry.data, entry.mtime_ns
        check_path(path)
        if path in seen or not seen.get(path.rpartition("/")[0]):
            raise ValueError("Duplicate entry or missing directory")
        seen[path] = data is None
        if data is not None and not isinstance(data, bytes):
            raise ValueError("Expected file bytes")
        if type(stamp) is not int or not -(1 << 63) <= stamp < 1 << 63:
            raise ValueError("Invalid modification time")
        name = path.encode()
        total += len(data) if data is not None else 0
        if total > MAX_BYTES:
            raise ValueError("Sandbox file limit exceeded")
        parts.append(HEADER.pack(len(name), -1 if data is None else len(data), stamp) + name)
        if data:
            parts.append(data)
    return parts


async def read_output(
    read: Callable[[int], Awaitable[bytes]], length: int, previous: tuple[Entry, ...],
    output_limit: int | None = None,
) -> tuple[Entry, ...]:
    # Read each file once. A temporary session can already hold a full tree.
    inputs = [entry for entry in previous if entry.path.startswith("input/")]
    remaining = MAX_BYTES - sum(len(entry.data or b"") for entry in inputs)
    if output_limit is not None:
        remaining = min(remaining, output_limit)
        if length > remaining + HEADER.size + MAX_PATH:
            raise ValueError("Sandbox output exceeds the single-file limit")
    seen = {"output": True}
    entries = []
    while length:
        header = await read(min(HEADER.size, length))
        if len(header) < HEADER.size or len(inputs) + len(entries) >= MAX_ENTRIES:
            raise ValueError("Invalid sandbox output")
        name_size, size, stamp = HEADER.unpack(header)
        length -= HEADER.size + name_size + max(size, 0)
        if name_size > MAX_PATH or not -1 <= size <= remaining or length < 0:
            raise ValueError("Invalid sandbox record length")
        path = (await read(name_size)).decode()
        check_path(path)
        if path in seen or not seen.get(path.rpartition("/")[0]):
            raise ValueError("Expected a unique entry under output")
        seen[path] = size == -1
        data = None if size == -1 else await read(size)
        entries.append(Entry(path, data, stamp))
        remaining -= max(size, 0)
    return tuple(entries)
