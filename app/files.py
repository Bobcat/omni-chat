"""Private, per-chat storage for opaque sandbox files."""

import asyncio
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
import ctypes
import logging
import os
from pathlib import Path
import shutil
import stat
import struct
from typing import BinaryIO
from uuid import UUID

from app.upstreams.sandbox.files import Entry, MAX_BYTES, MAX_ENTRIES, check_path, request_parts


_LIBC = ctypes.CDLL(None, use_errno=True)
# Linux x86-64 openat2 with RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV.
_OPENAT2 = 437
_RESOLVE = 0x08 | 0x04 | 0x01
_RENAME_EXCHANGE = 2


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


def cleanup_staging(database: Path, chat_ids: Iterable[str]) -> None:
    try:
        (database.parent / "files").lstat()
        with _root(database) as (_, root):
            for name in set(os.listdir(root)).intersection(chat_ids):
                try:
                    with _open(root, name, os.O_DIRECTORY) as (chat, _):
                        _discard_stage(chat)
                except OSError:
                    logging.getLogger(__name__).warning("Cannot clean up a staged chat directory.")
    except FileNotFoundError:
        return
    except OSError:
        logging.getLogger(__name__).warning("Cannot check chat storage for interrupted saves.")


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


def _snapshot(chat: int) -> tuple[Entry, ...]:
    entries = []
    remaining = MAX_BYTES

    def visit(directory: int, prefix: str) -> None:
        nonlocal remaining
        with os.scandir(directory) as children:
            for child in children:
                path = prefix + "/" + child.name
                check_path(path)
                if len(entries) >= MAX_ENTRIES:
                    raise ValueError("Too many chat files")
                with _entry(directory, child.name, remaining) as (fd, info):
                    if stat.S_ISDIR(info.st_mode):
                        entries.append(Entry(path, None, info.st_mtime_ns))
                        visit(fd, path)
                    else:
                        remaining -= info.st_size
                        with os.fdopen(fd, "rb", closefd=False) as source:
                            data = source.read(info.st_size + 1)
                        if len(data) != info.st_size:
                            raise ValueError("Chat file size changed")
                        entries.append(Entry(path, data, info.st_mtime_ns))

    for name in ("input", "output"):
        with _folder(chat, name) as folder:
            visit(folder, name)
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


class ChatFiles:
    def __init__(self, database: Path, chat_id: str, lock: asyncio.Lock, owned: Callable[[], bool]):
        self.database = database
        self.chat_id = str(UUID(chat_id))
        self.lock = lock
        self.owned = owned

    def require_owner(self) -> None:
        if not self.owned():
            raise PermissionError("Chat no longer available")

    def open_output(self, path: str) -> BinaryIO:
        self.require_owner()
        check_path("output/" + path)
        *folders, name = path.split("/")
        with ExitStack() as stack:
            directory = os.open(self.database.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            for part in ("files", self.chat_id, "output", *folders):
                directory, _ = stack.enter_context(_open(directory, part, os.O_DIRECTORY))
            with _entry(directory, name, MAX_BYTES) as (fd, info):
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Expected a file")
                return os.fdopen(os.dup(fd), "rb")

    def _load(self) -> tuple[Entry, ...]:
        self.require_owner()
        with _root(self.database) as (_, root), _folder(root, self.chat_id) as chat:
            _discard_stage(chat)
            return _snapshot(chat)

    async def load(self) -> tuple[Entry, ...]:
        return await _io(self._load)

    def _save(self, previous: tuple[Entry, ...], output: tuple[Entry, ...]) -> None:
        if any(not entry.path.startswith("output/") for entry in output):
            raise ValueError("Invalid output path")
        inputs = tuple(entry for entry in previous if entry.path.startswith("input/"))
        request_parts(inputs + output)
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
