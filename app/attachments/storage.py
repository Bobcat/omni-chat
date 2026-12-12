from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
from typing import BinaryIO
from uuid import UUID


class AttachmentStorage:
    def __init__(self, database: Path):
        database = database.resolve()
        self.root = database.with_name(f"{database.name}.files")

    @staticmethod
    def _sync_directory(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @contextmanager
    def locked(self):
        self.root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.mkdir(mode=0o700, exist_ok=True)
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise RuntimeError("The attachment root must be a private directory owned by OmniChat.")
        fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise RuntimeError("The attachment lock must be a regular file.")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another OmniChat process already owns this store.") from exc
            self._sync_directory(self.root.parent)
            yield self
        finally:
            os.close(fd)

    @contextmanager
    def stage(self, file_id: UUID):
        staged = self.root / f".stage-{file_id}"
        fd = os.open(staged, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w+b") as writer:
                yield writer
        finally:
            staged.unlink(missing_ok=True)

    def publish_staged(self, file_id: UUID) -> None:
        final = self.root / str(file_id)
        if os.path.lexists(final):
            raise FileExistsError(final)
        staged = self.root / f".stage-{file_id}"
        with staged.open("rb") as source:
            os.fsync(source.fileno())
        staged.replace(final)
        self._sync_directory(self.root)

    def open(self, file_id: UUID, size: int) -> BinaryIO:
        fd = os.open(self.root / str(file_id), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise FileNotFoundError("Attachment bytes do not match the record.")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    def remove(self, file_id: UUID) -> None:
        (self.root / str(file_id)).unlink(missing_ok=True)

    def sweep(self, referenced: set[str]) -> None:
        for path in self.root.iterdir():
            name = path.name.removeprefix(".stage-")
            try:
                canonical = str(UUID(name))
            except ValueError:
                continue
            if canonical == name and (name != path.name or name not in referenced):
                path.unlink(missing_ok=True)
