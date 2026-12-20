"""CSV files owned by one temporary session. Only quota accounting is shared."""

from io import BytesIO
from uuid import UUID, uuid4

from app.attachments.service import Attachments


class SessionFiles:
    def __init__(self, owner: str, chat_id: str, shared: Attachments):
        self.owner = owner
        self.chat_id = chat_id
        self.shared = shared
        self.records: dict[str, dict] = {}
        self.data: dict[str, bytes] = {}
        self.closed = False

    def reserve_csv(self, owner: str, chat_id: str, *, output: bool = False):
        if self.closed or (owner, chat_id) != (self.owner, self.chat_id):
            raise PermissionError("Temporary files unavailable.")
        return self.shared.reserve_csv(owner, chat_id, output=output)

    def publish(self, name: str, data: bytes, *, turn_id: int | None = None) -> dict:
        if self.closed:
            raise PermissionError("Temporary chat ended.")
        file_id = str(uuid4())
        kind = "upload" if turn_id is None else "output"
        record = {"id": file_id, "format": "csv", "name": name, "kind": kind,
                  "origin_turn_id": turn_id, "size_bytes": len(data)}
        self.data[file_id] = data
        self.records[file_id] = record
        self.shared.temporary_files[file_id] = (self.owner, self.chat_id, kind, len(data))
        return record

    def open(self, owner: str, chat_id: str, file_id: UUID) -> tuple[dict, BytesIO] | None:
        if self.closed or (owner, chat_id) != (self.owner, self.chat_id) or str(file_id) not in self.data:
            return None
        return self.records[str(file_id)], BytesIO(self.data[str(file_id)])

    def close(self) -> None:
        self.closed = True
        for file_id in self.records:
            self.shared.temporary_files.pop(file_id, None)
        self.records.clear()
        self.data.clear()
