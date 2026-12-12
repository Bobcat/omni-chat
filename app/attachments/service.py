import logging
from datetime import datetime, timedelta, timezone
from typing import BinaryIO
from uuid import UUID, uuid4

from app.attachments.storage import AttachmentStorage
from app.conversation.store import ChatStore


logger = logging.getLogger(__name__)


class Attachments:
    def __init__(self, store: ChatStore, storage: AttachmentStorage):
        self.store = store
        self.storage = storage

    def sweep(self) -> None:
        self.storage.sweep(self.store.file_ids())

    def list_files(self, owner: str, chat_id: str) -> list[dict]:
        return self.store.files(owner, chat_id)

    def expire(self, busy: set[str]) -> None:
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=30)).isoformat()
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
