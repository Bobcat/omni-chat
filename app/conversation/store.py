import asyncio
from contextlib import ExitStack, closing, contextmanager
import fcntl
import os
import stat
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

from app.config import LIMITS
from app.conversation.model import ChatTurn
from app.files import ChatFiles, FileQuota, recover_files, remove_chat_files


GUEST_AGE_S = LIMITS.guest_days * 86400


@contextmanager
def lock_store(database: Path):
    with ExitStack() as stack:
        database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = database.parent.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid()
                or directory.st_mode & 0o077):
            raise RuntimeError(
                f"OmniChat rejected {database.parent}. "
                "Choose a private database directory owned by the service user (mode 0700)."
            )
        lock = os.open(database.with_name(database.name + ".lock"),
                       os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        stack.callback(os.close, lock)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise RuntimeError("The chat store lock must be a private regular file owned by OmniChat.")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another OmniChat process already owns this store.") from exc
        yield


class ChatLimit(Exception):
    pass


class ChatStore:
    def __init__(self, path: Path):
        self.path = path
        self.quota = FileQuota()
        self._file_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        with self._connect() as db:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(turns)")}
            if columns and "messages" not in columns:
                raise RuntimeError("Stop OmniChat and run python -m app.conversation.upgrade on the chat database.")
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
                    model TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chats_owner_updated
                    ON chats(owner_id, updated_at DESC);
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY,
                    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    messages TEXT NOT NULL,
                    model TEXT NOT NULL,
                    mode TEXT,
                    status TEXT NOT NULL,
                    error_code TEXT,
                    tool_activity TEXT NOT NULL,
                    tool_outcomes TEXT NOT NULL,
                    rounds TEXT NOT NULL,
                    request_id TEXT
                );
                CREATE INDEX IF NOT EXISTS turns_chat ON turns(chat_id, id);
                CREATE INDEX IF NOT EXISTS turns_request ON turns(chat_id, request_id);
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

    def files_for(self, owner_id: str, chat_id: str, *, public: bool = False) -> ChatFiles:
        def owned() -> bool:
            try:
                with self._connect() as db:
                    return db.execute("""
                        SELECT 1 FROM chats JOIN guests ON guests.id = chats.owner_id
                        WHERE chats.owner_id = ? AND chats.id = ? AND guests.expires_at > ?
                    """, (owner_id, chat_id, int(time()))).fetchone() is not None
            except sqlite3.Error:
                return False

        return ChatFiles(self.path, chat_id, self.file_lock(chat_id), owned, self.quota, owner_id, public)

    def file_lock(self, chat_id: str) -> asyncio.Lock:
        return self._file_locks.setdefault(chat_id, asyncio.Lock())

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

    @staticmethod
    def _turn(row: sqlite3.Row) -> ChatTurn:
        return ChatTurn(
            messages=json.loads(row["messages"]), model=row["model"], mode=row["mode"],
            tool_activity=json.loads(row["tool_activity"]), id=row["id"], request_id=row["request_id"],
            status=row["status"], error_code=row["error_code"], tool_outcomes=json.loads(row["tool_outcomes"]),
            rounds=json.loads(row["rounds"]),
        )

    def turns(self, owner_id: str, chat_id: str) -> list[ChatTurn]:
        with self._connect() as db:
            return [self._turn(row) for row in db.execute("""
                SELECT turns.* FROM turns JOIN chats ON chats.id = turns.chat_id
                WHERE chats.owner_id = ? AND chats.id = ? ORDER BY turns.id
            """, (owner_id, chat_id))]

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
            SELECT COALESCE(SUM(length(CAST(messages AS BLOB)) + length(CAST(tool_activity AS BLOB))
                + length(CAST(tool_outcomes AS BLOB)) + length(CAST(rounds AS BLOB))
                + length(CAST(turns.model AS BLOB)) + 128), 0)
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
            saved = db.execute("SELECT * FROM turns WHERE chat_id=? AND request_id=? ORDER BY id DESC LIMIT 1",
                               pair).fetchone()
            if saved:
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

    def save_turn(self, owner_id: str, chat_id: str, turn: ChatTurn) -> None:
        def encode(value):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_owner(db, owner_id, chat_id)
            if turn.request_id and not db.execute("""
                DELETE FROM attempts WHERE chat_id=? AND request_id=? AND state='running'
            """, (chat_id, turn.request_id)).rowcount:
                raise sqlite3.IntegrityError("Reply was not claimed.")
            title = " ".join(turn.user.split())[:LIMITS.chat_title_chars]
            db.execute("UPDATE chats SET title = COALESCE(title, ?), updated_at = ? WHERE id = ?",
                       (title, datetime.now(timezone.utc).isoformat(), chat_id))
            cursor = db.execute("""
                INSERT INTO turns (chat_id, messages, model, mode, status, error_code, tool_activity,
                                   request_id, tool_outcomes, rounds)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (chat_id, encode(turn.messages), turn.model, turn.mode, turn.status, turn.error_code,
                  encode(turn.tool_activity), turn.request_id, encode(turn.tool_outcomes), encode(turn.rounds)))
            if turn.public:
                self._check_limit(db, owner_id)
        turn.id = cursor.lastrowid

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
