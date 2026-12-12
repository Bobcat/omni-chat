import logging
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

    def publish_upload(
        self, owner: str, chat_id: str, *, name: str, format: str, data: bytes,
    ) -> UUID | None:
        """Publish already-validated bytes. Phase 1 has no upload route."""
        file_id = uuid4()
        self.storage.publish(file_id, data)
        # If commit raises, startup checks whether the blob is referenced.
        if self.store.add_file(owner, chat_id, str(file_id), "upload", name, format, len(data)):
            return file_id
        self.storage.remove(file_id)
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
