from contextlib import contextmanager
import logging
from datetime import datetime, timedelta, timezone
import sqlite3
from typing import BinaryIO
from uuid import UUID, uuid4

from app.config import LIMITS
from app.attachments import AttachmentError
from app.attachments.storage import AttachmentStorage
from app.conversation.model import ChatTurn
from app.conversation.store import ChatStore


logger = logging.getLogger(__name__)


class CSVWriteBusy(AttachmentError):
    pass


class CSVStorageFull(AttachmentError):
    pass


class Attachments:
    def __init__(self, store: ChatStore, storage: AttachmentStorage):
        self.store = store
        self.storage = storage
        self.csv_write_chat: str | None = None
        self.temporary_files: dict[str, tuple[str, str, str, int]] = {}

    @contextmanager
    def reserve_csv(self, owner: str, chat_id: str, *, output: bool = False):
        # The store lock and this single writer cover saved and temporary files.
        if self.csv_write_chat is not None:
            raise CSVWriteBusy("Another CSV is being saved. Try again shortly.")
        try:
            saved = self.store.csv_usage()
            known = {row[0] for row in saved}
            pending = [path for path in self.storage.root.iterdir()
                       if path.name != ".lock" and path.name not in known]
            pending_bytes = sum(path.lstat().st_size for path in pending)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Could not check CSV capacity (%s)", type(exc).__name__)
            raise AttachmentError("CSV storage is unavailable.") from exc
        files = [(uid, chat, kind, size) for _, uid, chat, kind, size in saved]
        files.extend(self.temporary_files.values())
        if len(files) + len(pending) >= LIMITS.csv_files_total:
            raise CSVStorageFull(f"CSV storage is full ({LIMITS.csv_files_total} files across all guests).")
        if output:
            results = [(uid, chat, size) for uid, chat, kind, size in files if kind == "output"]
            guest = [size for uid, _, size in results if uid == owner]
            here = [size for uid, chat, size in results if uid == owner and chat == chat_id]
            if len(here) >= LIMITS.outputs_per_chat:
                raise CSVStorageFull(f"This chat has reached its limit of {LIMITS.outputs_per_chat} generated files.")
            if len(guest) >= LIMITS.outputs_per_guest:
                raise CSVStorageFull(f"You have reached the limit of {LIMITS.outputs_per_guest} generated files.")
            for used, limit, scope in (
                (sum(here), LIMITS.output_chat_bytes, "this chat"),
                (sum(guest), LIMITS.output_guest_bytes, "your chats"),
                (sum(size for _, _, size in results) + pending_bytes, LIMITS.output_total_bytes, "all guests"),
            ):
                if used + LIMITS.csv_output_bytes > limit:
                    raise CSVStorageFull(f"Cannot reserve an output within the {limit:,} byte limit for {scope}.")
        elif sum(uid == owner and kind == "upload" for uid, _, kind, _ in files) >= LIMITS.csv_uploads_per_guest:
            raise CSVStorageFull(f"You have reached the limit of {LIMITS.csv_uploads_per_guest} CSV uploads.")
        self.csv_write_chat = chat_id
        try:
            yield
        finally:
            self.csv_write_chat = None

    def sweep(self) -> None:
        self.storage.sweep(self.store.file_ids())

    def list_files(self, owner: str, chat_id: str) -> list[dict]:
        return self.store.files(owner, chat_id)

    def expire(self, busy: set[str]) -> None:
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=LIMITS.csv_expiry_days)).isoformat()
        self.reclaim(self.store.expired_csv(int(now.timestamp()), cutoff, busy))

    def publish_staged_upload(
        self, owner: str, chat_id: str, file_id: UUID, *, name: str, format: str, size: int,
    ) -> bool:
        self.storage.publish_staged(file_id)
        # If commit raises, startup checks whether the blob is referenced.
        if self.store.add_file(owner, chat_id, str(file_id), "upload", name, format, size):
            return True
        self.storage.remove(file_id)
        return False

    def save_csv_output(self, owner: str, chat_id: str, turn: ChatTurn, name: str, data: bytes) -> dict:
        file_id = uuid4()
        with self.storage.stage(file_id) as writer:
            writer.write(data)
            writer.flush()
            self.storage.publish_staged(file_id)
        # If commit raises, startup checks whether the blob is referenced.
        turn_id = self.store.save_turn(owner, chat_id, turn, csv_output=(str(file_id), name, len(data)))
        return {"id": str(file_id), "name": name, "format": "csv", "kind": "output", "origin_turn_id": turn_id}

    def publish_upload(
        self, owner: str, chat_id: str, *, name: str, format: str, data: bytes,
    ) -> UUID | None:
        """Publish already-validated bytes from trusted callers."""
        file_id = uuid4()
        with self.storage.stage(file_id) as writer:
            writer.write(data)
            writer.flush()
            if self.publish_staged_upload(owner, chat_id, file_id, name=name, format=format, size=len(data)):
                return file_id
        return None

    def open(self, owner: str, chat_id: str, file_id: UUID) -> tuple[dict, BinaryIO] | None:
        record = self.store.file(owner, chat_id, str(file_id))
        if record is None:
            return None
        try:
            return record, self.storage.open(file_id, record["size_bytes"])
        except OSError:
            return None

    def reclaim(self, file_ids: list[str]) -> None:
        for file_id in file_ids:
            try:
                self.storage.remove(UUID(file_id))
            except OSError:
                logger.exception("Could not reclaim an attachment. Startup sweep will retry.")
