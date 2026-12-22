from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
from time import time
from uuid import uuid4

from app.config import LIMITS
from app.conversation.model import ChatTurn


GUEST_AGE_S = LIMITS.guest_days * 86400


class ChatStore:
    def __init__(self, path: Path):
        self.path = path
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS guests (
                    id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL UNIQUE,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chats (
                    id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL REFERENCES guests(id),
                    title TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chats_owner_updated
                    ON chats(owner_id, updated_at DESC);
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY,
                    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    user_text TEXT NOT NULL,
                    assistant_text TEXT NOT NULL,
                    model TEXT NOT NULL,
                    tool_activity TEXT NOT NULL,
                    interrupted INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS turns_chat ON turns(chat_id, id);
            """)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(chats)")}
            if "model" not in columns:
                db.execute("ALTER TABLE chats ADD COLUMN model TEXT")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(turns)")}
            if "request_id" not in columns:
                db.execute("ALTER TABLE turns ADD COLUMN request_id TEXT")
            if "tool_outcomes" not in columns:
                db.execute("ALTER TABLE turns ADD COLUMN tool_outcomes TEXT NOT NULL DEFAULT '[]'")
            if "tool_rounds" not in columns:
                db.execute("ALTER TABLE turns ADD COLUMN tool_rounds TEXT NOT NULL DEFAULT '[]'")

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = FULL")
            yield db

    def owner(self, token: str | None) -> str | None:
        if token is None or len(token) != 43 or not token.isascii():
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT id FROM guests WHERE token_hash = ? AND expires_at > ?",
                (sha256(token.encode()).hexdigest(), int(time())),
            ).fetchone()
        return row["id"] if row is not None else None

    @staticmethod
    def _create_guest(db: sqlite3.Connection) -> tuple[str, str]:
        token = token_urlsafe(32)
        owner = str(uuid4())
        db.execute(
            "INSERT INTO guests VALUES (?, ?, ?)",
            (owner, sha256(token.encode()).hexdigest(), int(time()) + GUEST_AGE_S),
        )
        return owner, token

    def create_guest(self) -> tuple[str, str]:
        with self._connect() as db:
            return self._create_guest(db)

    def create_chat(self, owner_id: str | None, chat_id: str, model: str) -> tuple[str, str | None]:
        token = None
        with self._connect() as db:
            if owner_id is None:
                owner_id, token = self._create_guest(db)
            db.execute(
                "INSERT INTO chats (id, owner_id, updated_at, model) VALUES (?, ?, ?, ?)",
                (chat_id, owner_id, datetime.now(timezone.utc).isoformat(), model),
            )
        return owner_id, token

    def list_chats(self, owner_id: str) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id, title, updated_at FROM chats WHERE owner_id = ? "
                "ORDER BY updated_at DESC, id",
                (owner_id,),
            )]

    def get_chat(self, owner_id: str, chat_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT id, title, updated_at, model FROM chats WHERE owner_id = ? AND id = ?",
                (owner_id, chat_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def set_model(self, owner_id: str, chat_id: str, model: str) -> bool:
        with self._connect() as db:
            result = db.execute(
                "UPDATE chats SET model = ? WHERE owner_id = ? AND id = ?",
                (model, owner_id, chat_id),
            )
            return bool(result.rowcount)

    def turns(self, owner_id: str, chat_id: str) -> list[ChatTurn]:
        with self._connect() as db:
            return [
                ChatTurn(
                    row["user_text"], row["assistant_text"], row["model"],
                    json.loads(row["tool_activity"]),
                    bool(row["interrupted"]), row["id"], row["request_id"],
                    json.loads(row["tool_outcomes"]), json.loads(row["tool_rounds"]),
                )
                for row in db.execute("""
                    SELECT turns.* FROM turns JOIN chats ON chats.id = turns.chat_id
                    WHERE chats.owner_id = ? AND chats.id = ? ORDER BY turns.id
                """, (owner_id, chat_id))
            ]

    def save_turn(self, owner_id: str, chat_id: str, turn: ChatTurn) -> None:
        with self._connect() as db:
            title = " ".join(turn.user.split())[:LIMITS.chat_title_chars]
            updated = db.execute("""
                UPDATE chats SET title = COALESCE(title, ?), updated_at = ?
                WHERE owner_id = ? AND id = ?
            """, (title, datetime.now(timezone.utc).isoformat(), owner_id, chat_id))
            if not updated.rowcount:
                raise sqlite3.IntegrityError("Chat no longer exists.")
            db.execute("""
                INSERT INTO turns (chat_id, user_text, assistant_text, model, tool_activity,
                                   interrupted, request_id, tool_outcomes, tool_rounds)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                chat_id, turn.user, turn.assistant, turn.model,
                json.dumps(turn.tool_activity, ensure_ascii=False), turn.interrupted, turn.request_id,
                json.dumps(turn.tool_outcomes), json.dumps(turn.tool_rounds, ensure_ascii=False),
            ))

    def delete_chat(self, owner_id: str, chat_id: str) -> bool:
        with self._connect() as db:
            result = db.execute("DELETE FROM chats WHERE owner_id = ? AND id = ?", (owner_id, chat_id))
            return bool(result.rowcount)
