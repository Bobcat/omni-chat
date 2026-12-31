"""Private, per-chat storage for opaque sandbox files."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterable, Callable
from contextlib import ExitStack, contextmanager, nullcontext, suppress
import ctypes
from io import BytesIO
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import threading
from time import time_ns
from typing import BinaryIO
import unicodedata
from uuid import UUID, uuid4

from app.config import LIMITS
from app.upstreams.sandbox.files import Entry, MAX_BYTES, MAX_ENTRIES, check_path, request_parts


_LIBC = ctypes.CDLL(None, use_errno=True)
# Linux x86-64 openat2 with RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV.
_OPENAT2 = 437
_RESOLVE = 0x08 | 0x04 | 0x01
_RENAME_EXCHANGE = 2


class UploadLimit(ValueError):
    pass


class InvalidUploadName(ValueError):
    pass


def _input_name(name: str) -> str:
    name = unicodedata.normalize("NFC", name)
    if "/" in name:
        raise InvalidUploadName("Choose a filename without a directory path.")
    try:
        check_path("input/" + name)
    except ValueError as exc:
        raise InvalidUploadName(str(exc)) from exc
    return name


@contextmanager
def _open(parent: int, name: str, flags: int):
    how = struct.pack("=QQQ", flags | os.O_CLOEXEC, 0, _RESOLVE)
    fd = _LIBC.syscall(_OPENAT2, parent, os.fsencode(name), how, len(how))
    if fd < 0:
        raise OSError(ctypes.get_errno(), "Cannot open chat file")
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("Chat storage must be private")
        yield fd, info
    finally:
        os.close(fd)


@contextmanager
def _folder(parent: int, name: str):
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    with _open(parent, name, os.O_RDONLY | os.O_DIRECTORY) as (fd, _):
        yield fd


@contextmanager
def _root(database: Path):
    parent = os.open(database.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _folder(parent, "files") as fd:
            yield parent, fd
    finally:
        os.close(parent)


def _remove(parent: int, name: str) -> None:
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError("Chat storage requires symlink-safe removal")
    try:
        shutil.rmtree(name, dir_fd=parent)
    except FileNotFoundError:
        pass


def remove_chat_files(database: Path, chat_id: str) -> None:
    try:
        (database.parent / "files").lstat()
    except FileNotFoundError:
        return
    with _root(database) as (_, root):
        _remove(root, str(UUID(chat_id)))
        os.fsync(root)


def _discard_stage(chat: int) -> None:
    if ".new" in os.listdir(chat):
        # After a crash either tree can be staged. Only output is authoritative.
        with _open(chat, "output", os.O_DIRECTORY), _open(chat, ".new", os.O_DIRECTORY):
            os.fsync(chat)
        _remove(chat, ".new")
        os.fsync(chat)


class FileQuota:
    """The exclusive store owner rebuilds usage from the published trees on startup."""

    def __init__(self):
        self.lock = threading.Lock()
        self.chats: dict[str, tuple[str, int]] = {}
        self.guests: Counter[str] = Counter()
        self.total = 0
        self.uploads = asyncio.Semaphore(4)
        self.public_uploads = asyncio.Semaphore(3)
        self.downloads = asyncio.Semaphore(8)
        self.public_downloads = asyncio.Semaphore(7)

    def _record(self, chat: str, owner: str, size: int) -> None:
        old_owner, old_size = self.chats.pop(chat, (owner, 0))
        self.total += size - old_size
        self.guests[old_owner] -= old_size
        if not self.guests[old_owner]:
            del self.guests[old_owner]
        if size:
            self.chats[chat] = (owner, size)
            self.guests[owner] += size

    def forget(self, chat: str) -> None:
        with self.lock:
            self._record(chat, "", 0)

    @contextmanager
    def publish(self, chat: str, owner: str, public: bool, size: int):
        # Serialize just the final check and atomic rename across chats.
        with self.lock:
            growth = size - self.chats.get(chat, (owner, 0))[1]
            if growth > 0:
                if public and self.guests[owner] + growth > LIMITS.public_guest_file_bytes:
                    raise UploadLimit("Your saved chats have reached their file storage limit.")
                reserve = LIMITS.local_file_reserve_bytes if public else 0
                if self.total + growth > LIMITS.total_file_bytes - reserve:
                    raise UploadLimit("The server has reached its file storage limit.")
            yield
            self._record(chat, owner, size)


def recover_files(database: Path, owners: dict[str, str], quota: FileQuota) -> None:
    try:
        (database.parent / "files").lstat()
        with _root(database) as (_, root):
            for name in set(os.listdir(root)).intersection(owners):
                try:
                    with _open(root, name, os.O_DIRECTORY) as (chat, _):
                        # Only startup holds the exclusive store lock with no active uploads.
                        for item in os.listdir(chat):
                            if re.fullmatch(r"\.upload-[0-9a-f]{32}", item):
                                os.unlink(item, dir_fd=chat)
                        _discard_stage(chat)
                        size = sum(info.st_size for _, _, info in _entries(chat) if stat.S_ISREG(info.st_mode))
                except (OSError, ValueError):
                    size = MAX_BYTES
                    logging.getLogger(__name__).warning("Cannot recover a chat directory. Reserving its full quota.")
                quota._record(name, owners[name], size)
    except FileNotFoundError:
        return


@contextmanager
def _entry(directory: int, name: str, remaining: int):
    with _open(directory, name, os.O_PATH) as (_, info):
        folder = stat.S_ISDIR(info.st_mode)
        if not folder and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > remaining):
            raise ValueError("Invalid chat file")
        flags = os.O_DIRECTORY if folder else os.O_NONBLOCK
        with _open(directory, name, os.O_RDONLY | flags) as (fd, opened):
            if not os.path.samestat(info, opened):
                raise ValueError("Chat file changed")
            yield fd, info


def _entries(chat: int, *, create: bool = True):
    count = 0
    remaining = MAX_BYTES

    def visit(directory: int, prefix: str):
        nonlocal count, remaining
        with os.scandir(directory) as children:
            for child in children:
                path = prefix + "/" + child.name
                check_path(path)
                count += 1
                if count > MAX_ENTRIES:
                    raise ValueError("Too many chat files")
                with _entry(directory, child.name, remaining) as (fd, info):
                    yield path, fd, info
                    if stat.S_ISDIR(info.st_mode):
                        yield from visit(fd, path)
                    else:
                        remaining -= info.st_size

    for name in ("input", "output"):
        with ExitStack() as stack:
            if create:
                folder = stack.enter_context(_folder(chat, name))
            else:
                try:
                    folder, _ = stack.enter_context(_open(chat, name, os.O_DIRECTORY))
                except FileNotFoundError:
                    continue
            yield from visit(folder, name)


def _snapshot(chat: int) -> tuple[Entry, ...]:
    entries = []
    for path, fd, info in _entries(chat):
        data = None
        if stat.S_ISREG(info.st_mode):
            with os.fdopen(fd, "rb", closefd=False) as source:
                data = source.read(info.st_size + 1)
            if len(data) != info.st_size:
                raise ValueError("Chat file size changed")
        entries.append(Entry(path, data, info.st_mtime_ns))
    return tuple(entries)


def _sync_entry(fd: int, stamp: int) -> None:
    os.utime(fd, ns=(stamp,) * 2)
    if os.fstat(fd).st_mtime_ns != stamp:
        raise ValueError("Cannot preserve modification time")
    os.fsync(fd)


def _write_tree(directory: int, output: tuple[Entry, ...]) -> None:
    # Only this writer can reach the fresh staging directory.
    for entry in output:
        name = entry.path.removeprefix("output/")
        if entry.data is None:
            os.mkdir(name, mode=0o700, dir_fd=directory)
        else:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as target:
                target.write(entry.data)
                target.flush()
                _sync_entry(fd, entry.mtime_ns)
    for entry in reversed(output):
        if entry.data is None:
            name = entry.path.removeprefix("output/")
            with _open(directory, name, os.O_DIRECTORY) as (fd, _):
                _sync_entry(fd, entry.mtime_ns)
    os.fsync(directory)


def _exchange(chat: int) -> None:
    if not hasattr(_LIBC, "renameat2"):
        raise OSError("Chat storage requires renameat2")
    if _LIBC.renameat2(chat, b".new", chat, b"output", _RENAME_EXCHANGE) < 0:
        raise OSError(ctypes.get_errno(), "Cannot exchange chat directories")


async def _io(operation, *args):
    # Cancelling an asyncio task does not stop its worker thread.
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        task.exception()
        raise asyncio.CancelledError
    return task.result()


def _replacement(previous: tuple[Entry, ...], output: tuple[Entry, ...]) -> tuple[Entry, ...]:
    if any(not entry.path.startswith("output/") for entry in output):
        raise ValueError("Invalid output path")
    combined = tuple(entry for entry in previous if entry.path.startswith("input/")) + output
    request_parts(combined)
    return combined


class TemporaryFiles:
    """One session operation owns the tree. Parallel tools share this lock."""

    def __init__(self, entries: dict[str, Entry], owned: Callable[[], bool]):
        self.entries = entries
        self.owned = owned
        self.lock = asyncio.Lock()
        # A Bash replacement and an incoming download share one 64 MiB staging allowance.
        self.staging = asyncio.Lock()

    def require_owner(self) -> None:
        if not self.owned():
            raise PermissionError("Temporary Chat ended")

    async def upload(self, name: str, chunks: AsyncIterable[bytes], *, replace: bool) -> str:
        name = _input_name(name)
        path = "input/" + name
        self.require_owner()
        if path in self.entries and not replace:
            raise FileExistsError
        if path not in self.entries and len(self.entries) >= MAX_ENTRIES:
            raise UploadLimit
        remaining = MAX_BYTES - sum(len(e.data or b"") for e in self.entries.values() if e.path != path)
        with BytesIO() as staged:
            async for chunk in chunks:
                if staged.tell() + len(chunk) > remaining:
                    raise UploadLimit
                staged.write(chunk)
            self.require_owner()
            self.entries[path] = Entry(path, staged.getvalue(), time_ns())
        return name

    def uploaded_names(self, names: list[str]) -> list[str]:
        checked = list(dict.fromkeys(_input_name(name) for name in names))
        if any("input/" + name not in self.entries for name in checked):
            raise ValueError("Missing input")
        return checked

    def output(self, path: str) -> bytes:
        return self._file("output/" + path)

    def _file(self, path: str) -> bytes:
        check_path(path)
        entry = self.entries.get(path)
        if entry is None or entry.data is None:
            raise FileNotFoundError
        return entry.data

    async def read_file(self, path: str, limit: int) -> bytes:
        self.require_owner()
        return self._file(path)[:limit]

    async def load(self) -> tuple[Entry, ...]:
        self.require_owner()
        return tuple(self.entries.values())

    async def save(self, previous: tuple[Entry, ...], output: tuple[Entry, ...]) -> None:
        combined = _replacement(previous, output)
        self.require_owner()
        self.entries.clear()
        self.entries.update((entry.path, entry) for entry in combined)


class ChatFiles:
    def __init__(self, database: Path, chat_id: str, lock: asyncio.Lock, owned: Callable[[], bool],
                 quota: FileQuota, owner: str, public: bool):
        self.database = database
        self.chat_id = str(UUID(chat_id))
        self.quota = quota
        self.owner = owner
        self.public = public
        self.lock = lock
        self.owned = owned

    def require_owner(self) -> None:
        if not self.owned():
            raise PermissionError("Chat no longer available")

    async def upload(self, name: str, chunks: AsyncIterable[bytes], *, replace: bool) -> str:
        name = _input_name(name)
        # Wait for public capacity before taking a shared slot.
        async with self.quota.public_uploads if self.public else nullcontext(), self.quota.uploads:
            return await self._upload(name, chunks, replace)

    async def _upload(self, name: str, chunks: AsyncIterable[bytes], replace: bool) -> str:
        self.require_owner()
        with _root(self.database) as (parent, root), _folder(root, self.chat_id) as chat:
            stage = ".upload-" + uuid4().hex
            fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=chat)
            try:
                size = 0
                with os.fdopen(fd, "wb") as target:
                    async for chunk in chunks:
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise UploadLimit
                        await _io(target.write, chunk)
                    await _io(target.flush)
                    await _io(os.fsync, fd)
                async with self.lock:
                    await _io(self._publish_input, parent, root, chat, stage, name, size, replace)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(stage, dir_fd=chat)
        return name

    def _publish_input(self, parent: int, root: int, chat: int, stage: str, name: str, size: int, replace: bool) -> None:
        self.require_owner()
        _discard_stage(chat)
        count = 1
        for path, _, info in _entries(chat):
            if path == "input/" + name:
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Invalid input file")
                if not replace:
                    raise FileExistsError
                continue
            count += 1
            if stat.S_ISREG(info.st_mode):
                size += info.st_size
        if count > MAX_ENTRIES or size > MAX_BYTES:
            raise UploadLimit
        with _open(chat, "input", os.O_DIRECTORY) as (inputs, _):
            self.require_owner()
            with self.quota.publish(self.chat_id, self.owner, self.public, size):
                os.replace(stage, name, src_dir_fd=chat, dst_dir_fd=inputs)
            for directory in (inputs, chat, root, parent):
                os.fsync(directory)

    @contextmanager
    def _directory(self, *folders: str):
        self.require_owner()
        with ExitStack() as stack:
            directory = os.open(self.database.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            for part in ("files", self.chat_id, *folders):
                directory, _ = stack.enter_context(_open(directory, part, os.O_DIRECTORY))
            yield directory

    def uploaded_names(self, names: list[str]) -> list[str]:
        checked = list(dict.fromkeys(_input_name(name) for name in names))
        with self._directory("input") as inputs:
            for name in checked:
                with _entry(inputs, name, MAX_BYTES) as (_, info):
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError("Invalid input file")
        return checked

    async def list_files(self) -> dict[str, list]:
        async with self.lock:
            return await _io(self._list_files)

    def _list_files(self) -> dict[str, list]:
        files = {"input": [], "output": []}
        with ExitStack() as stack:
            try:
                chat = stack.enter_context(self._directory())
            except FileNotFoundError:
                return files
            for path, _, info in _entries(chat, create=False):
                if stat.S_ISREG(info.st_mode):
                    tree, name = path.split("/", 1)
                    files[tree].append({"path": name, "size": info.st_size})
        for rows in files.values():
            rows.sort(key=lambda row: row["path"])
        return files

    def open_download(self, tree: str, path: str) -> BinaryIO:
        check_path(tree + "/" + path)
        if tree == "input" and _input_name(path) != path:
            raise ValueError("Invalid input name")
        *folders, name = path.split("/")
        with self._directory(tree, *folders) as directory:
            with _entry(directory, name, MAX_BYTES) as (fd, info):
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Expected a file")
                return os.fdopen(os.dup(fd), "rb")

    async def read_file(self, path: str, limit: int) -> bytes:
        with self.open_download(*path.split("/", 1)) as source:
            return await _io(source.read, limit)

    def _load(self) -> tuple[Entry, ...]:
        self.require_owner()
        with _root(self.database) as (_, root), _folder(root, self.chat_id) as chat:
            _discard_stage(chat)
            return _snapshot(chat)

    async def load(self) -> tuple[Entry, ...]:
        return await _io(self._load)

    def _save(self, previous: tuple[Entry, ...], output: tuple[Entry, ...]) -> None:
        combined = _replacement(previous, output)
        size = sum(len(entry.data or b"") for entry in combined)
        self.require_owner()
        with _root(self.database) as (parent, root), _open(root, self.chat_id, os.O_DIRECTORY) as (chat, _):
            # The first snapshot may have created the whole path down to output.
            os.fsync(chat)
            os.fsync(root)
            os.fsync(parent)
            os.mkdir(".new", mode=0o700, dir_fd=chat)
            try:
                with _open(chat, ".new", os.O_DIRECTORY) as (staged, _):
                    _write_tree(staged, output)
                with _open(chat, "output", os.O_DIRECTORY):
                    os.fsync(chat)
                self.require_owner()
                with self.quota.publish(self.chat_id, self.owner, self.public, size):
                    _exchange(chat)
            except (OSError, ValueError):
                _remove(chat, ".new")
                raise
            os.fsync(chat)
            try:
                _remove(chat, ".new")
                os.fsync(chat)
            except OSError:
                logging.getLogger(__name__).warning("Chat files saved. Will retry cleanup on access or restart.")

    async def save(self, previous: tuple[Entry, ...], output: tuple[Entry, ...]) -> None:
        await _io(self._save, previous, output)
