from contextlib import contextmanager
import logging
from datetime import datetime, timedelta, timezone
import sqlite3
from typing import BinaryIO
from uuid import UUID, uuid4

from app.attachments import AttachmentError
from app.attachments.storage import AttachmentStorage
from app.conversation.model import ChatTurn
from app.conversation.store import ChatStore


logger = logging.getLogger(__name__)
MAX_FILES_PER_OWNER = 10
MAX_FILES_TOTAL = 128


class CSVWriteBusy(AttachmentError):
    pass


class CSVStorageFull(AttachmentError):
    pass


class Attachments:
    def __init__(self, store: ChatStore, storage: AttachmentStorage):
        self.store = store
        self.storage = storage
        self.csv_write_chat: str | None = None

    @contextmanager
    def reserve_csv(self, owner: str, chat_id: str):
        if self.csv_write_chat is not None:
            raise CSVWriteBusy("Another CSV is being saved. Try again shortly.")
        try:
            count, total = self.store.csv_counts(owner)
        except sqlite3.Error as exc:
            logger.warning("Could not check CSV capacity (%s)", type(exc).__name__)
            raise AttachmentError("CSV storage is unavailable.") from exc
        if count >= MAX_FILES_PER_OWNER or total >= MAX_FILES_TOTAL:
            raise CSVStorageFull("CSV storage is full. Delete a chat with CSVs or try again later.")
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
        cutoff = (now - timedelta(days=30)).isoformat()
        self.reclaim(self.store.expired_csv(int(now.timestamp()), cutoff, busy))

    def publish_staged_upload(
        self, owner: str, chat_id: str, file_id: UUID, *, name: str, format: str, size: int, local_only: bool = False,
    ) -> bool:
        self.storage.publish_staged(file_id)
        # If commit raises, startup checks whether the blob is referenced.
        if self.store.add_file(owner, chat_id, str(file_id), "upload", name, format, size, local_only=local_only):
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
