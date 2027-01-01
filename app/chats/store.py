"""Store chats in SQLite and manage guest ownership, expiry and recovery."""

import asyncio
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
from time import time
from uuid import uuid4
from weakref import WeakValueDictionary

from app.chats.files import ChatFiles, FileQuota, recover_files, remove_chat_files
from app.chats.turns import ChatTurn
from app.config import LIMITS, TOOL_HISTORY_MODE, ChatSettings


GUEST_AGE_S = LIMITS.guest_days * 86400


def _initial_title(user: str) -> str:
    return " ".join(user.split())[:LIMITS.chat_title_chars]


class ChatLimit(Exception):
    pass


class ChatStore:
    def __init__(self, path: Path):
        self.path = path
        self.quota = FileQuota()
        self._file_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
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
                    model TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    tool_history_mode TEXT NOT NULL,
                    transcript_access INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chats_owner_updated
                    ON chats(owner_id, updated_at DESC);
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY,
                    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    request_id TEXT,
                    record BLOB NOT NULL,
                    UNIQUE(chat_id, request_id)
                );
                CREATE INDEX IF NOT EXISTS turns_chat ON turns(chat_id, id);
                CREATE TABLE IF NOT EXISTS chat_titles (
                    chat_id TEXT PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
                    turn_id INTEGER REFERENCES turns(id) ON DELETE CASCADE,
                    title TEXT
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    request_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    files TEXT,
                    PRIMARY KEY (chat_id, request_id)
                );
                UPDATE attempts SET state = 'unconfirmed' WHERE state = 'running';
                CREATE TABLE IF NOT EXISTS pending_file_deletions (chat_id TEXT PRIMARY KEY);
            """)
            pending = db.execute("SELECT chat_id FROM pending_file_deletions").fetchall()
            owners = dict(db.execute("SELECT id, owner_id FROM chats"))
            owners.update((row["chat_id"], "") for row in pending)
            recover_files(path, owners, self.quota)
        for row in pending:
            try:
                self.finish_deletion(row["chat_id"])
            except OSError:
                logging.getLogger(__name__).warning("Chat file cleanup failed. Will retry on restart.")

    def owns_chat(self, owner_id: str, chat_id: str) -> bool:
        try:
            with self._connect() as db:
                return db.execute("""
                    SELECT 1 FROM chats JOIN guests ON guests.id = chats.owner_id
                    WHERE chats.owner_id = ? AND chats.id = ? AND guests.expires_at > ?
                """, (owner_id, chat_id, int(time()))).fetchone() is not None
        except sqlite3.Error:
            return False

    def files_for(self, owner_id: str, chat_id: str, *, public: bool = False) -> ChatFiles:
        return ChatFiles(self.path, chat_id, self.file_lock(chat_id), lambda: self.owns_chat(owner_id, chat_id),
                         self.quota, owner_id, public)

    def file_lock(self, chat_id: str) -> asyncio.Lock:
        return self._file_locks.setdefault(chat_id, asyncio.Lock())

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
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

    def renew(self, owner: str) -> bool:
        with self._connect() as db:
            now = int(time())
            return bool(db.execute(
                "UPDATE guests SET expires_at = ? WHERE id = ? AND expires_at > ?",
                (now + GUEST_AGE_S, owner, now),
            ).rowcount)

    def remaining(self, owner: str) -> int:
        with self._connect() as db:
            row = db.execute("SELECT expires_at FROM guests WHERE id = ?", (owner,)).fetchone()
            return row[0] - int(time()) if row else 0

    def expire_guests(self) -> list[str]:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time())
            db.execute("""
                INSERT INTO pending_file_deletions
                SELECT chats.id FROM chats JOIN guests ON owner_id = guests.id WHERE expires_at <= ?
            """, (now,))
            db.execute("DELETE FROM chats WHERE id IN (SELECT chat_id FROM pending_file_deletions)")
            db.execute("DELETE FROM guests WHERE expires_at <= ?", (now,))
            return [row[0] for row in db.execute("SELECT chat_id FROM pending_file_deletions")]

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

    def create_chat(self, owner_id: str | None, chat_id: str, model: str, *,
                    tool_history_mode: str = TOOL_HISTORY_MODE, transcript_access: bool = True) -> tuple[str, str | None]:
        token = None
        with self._connect() as db:
            if owner_id is None:
                owner_id, token = self._create_guest(db)
            db.execute(
                "INSERT INTO chats (id, owner_id, updated_at, model, tool_history_mode, transcript_access) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (chat_id, owner_id, datetime.now(timezone.utc).isoformat(), model, tool_history_mode, transcript_access),
            )
            db.execute("INSERT INTO chat_titles(chat_id) VALUES (?)", (chat_id,))
        return owner_id, token

    def list_chats(self, owner_id: str) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id, COALESCE(t.title, chats.title) AS title, updated_at "
                "FROM chats LEFT JOIN chat_titles t ON t.chat_id = id WHERE owner_id = ? "
                "ORDER BY updated_at DESC, id",
                (owner_id,),
            )]

    def get_chat(self, owner_id: str, chat_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT id, COALESCE(t.title, chats.title) AS title, updated_at, model, tool_history_mode, transcript_access "
                "FROM chats LEFT JOIN chat_titles t ON t.chat_id = id WHERE owner_id = ? AND id = ?",
                (owner_id, chat_id),
            ).fetchone()
        if row is None:
            return None
        chat = dict(row)
        chat["settings"] = ChatSettings(tool_history_mode=chat.pop("tool_history_mode"),
                                        transcript_access=bool(chat.pop("transcript_access")))
        return chat

    def set_title(self, owner_id: str, chat_id: str, title: str) -> bool:
        with self._connect() as db:
            # A manual title has no source turn. A late suggestion can no longer match it.
            return bool(db.execute(
                "INSERT OR REPLACE INTO chat_titles(chat_id, title) "
                "SELECT id, ? FROM chats WHERE owner_id = ? AND id = ?", (title, owner_id, chat_id),
            ).rowcount)

    def finish_title(self, chat_id: str, turn_id: int, title: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE chat_titles SET title=? WHERE chat_id=? AND turn_id=?", (title, chat_id, turn_id))

    def set_settings(self, owner_id: str, chat_id: str, settings: ChatSettings) -> bool:
        with self._connect() as db:
            return bool(db.execute(
                "UPDATE chats SET tool_history_mode = ?, transcript_access = ? WHERE owner_id = ? AND id = ?",
                (settings.tool_history_mode, settings.transcript_access, owner_id, chat_id),
            ).rowcount)

    def set_model(self, owner_id: str, chat_id: str, model: str) -> bool:
        with self._connect() as db:
            result = db.execute(
                "UPDATE chats SET model = ? WHERE owner_id = ? AND id = ?",
                (model, owner_id, chat_id),
            )
            return bool(result.rowcount)

    @staticmethod
    def _turn(row: sqlite3.Row) -> ChatTurn:
        return ChatTurn(**json.loads(row["record"]), id=row["id"], request_id=row["request_id"])

    def turns(self, owner_id: str, chat_id: str) -> list[ChatTurn]:
        with self._connect() as db:
            return [self._turn(row) for row in db.execute("""
                SELECT turns.* FROM turns JOIN chats ON chats.id = turns.chat_id
                WHERE chats.owner_id = ? AND chats.id = ? AND length(record) > 0 ORDER BY turns.id
            """, (owner_id, chat_id))]

    def turn(self, owner_id: str, chat_id: str, turn_id: int) -> ChatTurn | None:
        if not 0 < turn_id < 2**63:
            return None
        with self._connect() as db:
            row = db.execute("""
                SELECT turns.* FROM turns JOIN chats ON chats.id = turns.chat_id
                JOIN guests ON guests.id = chats.owner_id
                WHERE guests.id = ? AND guests.expires_at > ? AND chats.id = ? AND turns.id = ? AND length(record) > 0
            """, (owner_id, int(time()), chat_id, turn_id)).fetchone()
        return self._turn(row) if row else None

    def delete_last_turn(self, owner: str, chat_id: str, turn_id: int) -> ChatTurn | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_owner(db, owner, chat_id)
            if db.execute("SELECT 1 FROM attempts WHERE chat_id=? AND state='running'", (chat_id,)).fetchone():
                return None
            row = db.execute("""
                SELECT * FROM turns WHERE chat_id=? AND length(record)>0 ORDER BY id DESC LIMIT 1
            """, (chat_id,)).fetchone()
            if not row or row["id"] != turn_id:
                return None
            # Keep both IDs reserved so a stale delete or send cannot affect a later turn.
            db.execute("UPDATE turns SET record=X'' WHERE id=?", (turn_id,))
            db.execute("UPDATE chat_titles SET title=NULL, turn_id=NULL WHERE chat_id=? AND turn_id=?", (chat_id, turn_id))
            turn = self._turn(row)
            db.execute("""
                UPDATE chats SET title=NULL WHERE id=? AND title=? AND NOT EXISTS (
                    SELECT 1 FROM turns WHERE chat_id=? AND length(record)>0
                )
            """, (chat_id, _initial_title(turn.user), chat_id))
            return turn

    @staticmethod
    def _require_owner(db, owner: str, chat_id: str) -> None:
        if not db.execute("""
            SELECT 1 FROM chats JOIN guests ON owner_id = guests.id
            WHERE chats.id = ? AND owner_id = ? AND expires_at > ?
        """, (chat_id, owner, int(time()))).fetchone():
            raise sqlite3.IntegrityError("Chat no longer exists.")

    @staticmethod
    def _check_limit(db, owner: str) -> None:
        # Count UTF-8 bytes of the stored fields. Reserve space for each outstanding or sealed ID.
        size = db.execute("""
            SELECT COALESCE(SUM(length(record) + 128), 0)
            FROM turns JOIN chats ON chats.id = turns.chat_id WHERE owner_id = ?
        """, (owner,)).fetchone()[0]
        size += 128 * db.execute("""
            SELECT COUNT(*) FROM attempts JOIN chats ON chats.id = attempts.chat_id WHERE owner_id = ?
        """, (owner,)).fetchone()[0]
        if size > LIMITS.public_guest_turn_bytes:
            raise ChatLimit("Saved chat storage is full. Delete a chat to free space.")

    def attempt(self, owner: str, chat_id: str, key: str, *, public: bool, seal: str | None = None) -> dict:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_owner(db, owner, chat_id)
            pair = (chat_id, key)
            saved = db.execute("SELECT * FROM turns WHERE chat_id=? AND request_id=?", pair).fetchone()
            if saved:
                if not saved["record"]:
                    return {"state": "deleted", "turns": []}
                return {"state": "saved", "turns": [self._turn(saved).for_browser()] if seal else []}
            row = db.execute("SELECT state, files FROM attempts WHERE chat_id=? AND request_id=?", pair).fetchone()
            if row:
                outcome = {"state": row["state"], "turns": []}
                if row["files"]:
                    outcome["files"] = row["files"]
                return outcome
            db.execute("INSERT INTO attempts (chat_id, request_id, state) VALUES (?,?,?)", (*pair, seal or "running"))
            if public:
                self._check_limit(db, owner)
            return {"state": seal or "claimed", "turns": []}

    def end_attempt(self, chat_id: str, key: str, state: str, files: str | None = None) -> None:
        with self._connect() as db:
            db.execute("UPDATE attempts SET state=?, files=? WHERE chat_id=? AND request_id=? AND state='running'",
                       (state, files, chat_id, key))

    def save_turn(self, owner_id: str, chat_id: str, turn: ChatTurn) -> bool:
        record = turn.to_json().encode("utf-8")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_owner(db, owner_id, chat_id)
            if turn.request_id and not db.execute("""
                DELETE FROM attempts WHERE chat_id=? AND request_id=? AND state='running'
            """, (chat_id, turn.request_id)).rowcount:
                raise sqlite3.IntegrityError("Reply was not claimed.")
            db.execute("UPDATE chats SET title = COALESCE(title, ?), updated_at = ? WHERE id = ?",
                       (_initial_title(turn.user), datetime.now(timezone.utc).isoformat(), chat_id))
            cursor = db.execute("INSERT INTO turns (chat_id, request_id, record) VALUES (?, ?, ?)",
                                (chat_id, turn.request_id, record))
            generate = turn.status == "completed" and not turn.answer_notice() and db.execute(
                "UPDATE chat_titles SET turn_id=? WHERE chat_id=? AND turn_id IS NULL AND title IS NULL",
                (cursor.lastrowid, chat_id),
            ).rowcount
            if turn.public:
                self._check_limit(db, owner_id)
        turn.id = cursor.lastrowid
        return bool(generate)

    def delete_chat(self, owner_id: str, chat_id: str) -> bool:
        with self._connect() as db:
            result = db.execute("DELETE FROM chats WHERE owner_id = ? AND id = ?", (owner_id, chat_id))
            if not result.rowcount:
                return False
            db.execute("INSERT INTO pending_file_deletions VALUES (?)", (chat_id,))
        self.finish_deletion(chat_id)
        return True

    def finish_deletion(self, chat_id: str) -> None:
        remove_chat_files(self.path, chat_id)
        self.quota.forget(chat_id)
        with self._connect() as db:
            db.execute("DELETE FROM pending_file_deletions WHERE chat_id = ?", (chat_id,))
