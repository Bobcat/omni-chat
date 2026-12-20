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
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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
                CREATE UNIQUE INDEX IF NOT EXISTS turns_chat_identity ON turns(chat_id, id);
                CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY NOT NULL,
                    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL CHECK (kind IN ('upload', 'output')),
                    name TEXT NOT NULL,
                    format TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
                    created_at TEXT NOT NULL,
                    origin_turn_id INTEGER,
                    UNIQUE (chat_id, id),
                    CHECK ((kind = 'output') = (origin_turn_id IS NOT NULL)),
                    FOREIGN KEY (chat_id, origin_turn_id)
                        REFERENCES turns(chat_id, id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS turn_files (
                    chat_id TEXT NOT NULL,
                    turn_id INTEGER NOT NULL,
                    file_id TEXT NOT NULL,
                    PRIMARY KEY (chat_id, turn_id, file_id),
                    FOREIGN KEY (chat_id, turn_id) REFERENCES turns(chat_id, id) ON DELETE CASCADE,
                    FOREIGN KEY (chat_id, file_id) REFERENCES files(chat_id, id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS audio_attachments (
                    id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transcription_jobs (
                    id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                    attachment_id TEXT NOT NULL UNIQUE REFERENCES audio_attachments(id) ON DELETE CASCADE,
                    turn_id INTEGER NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
                    state TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL,
                    queue_deadline REAL NOT NULL,
                    run_deadline REAL,
                    transcript TEXT,
                    error TEXT,
                    summary TEXT,
                    summary_failed INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS transcription_jobs_chat ON transcription_jobs(chat_id, turn_id);
            """)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(chats)")}
            if "model" not in columns:
                db.execute("ALTER TABLE chats ADD COLUMN model TEXT")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(turns)")}
            if "request_id" not in columns:
                db.execute("ALTER TABLE turns ADD COLUMN request_id TEXT")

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
            links: dict[int, list[str]] = {}
            for row in db.execute("""
                SELECT turn_files.turn_id, turn_files.file_id FROM turn_files JOIN chats ON chats.id = turn_files.chat_id
                WHERE chats.owner_id = ? AND chats.id = ?
            """, (owner_id, chat_id)):
                links.setdefault(row["turn_id"], []).append(row["file_id"])
            return [
                ChatTurn(
                    row["user_text"], row["assistant_text"], row["model"],
                    json.loads(row["tool_activity"]), bool(row["interrupted"]), row["id"],
                    tuple(links.get(row["id"], ())), row["request_id"],
                )
                for row in db.execute("""
                    SELECT turns.* FROM turns JOIN chats ON chats.id = turns.chat_id
                    WHERE chats.owner_id = ? AND chats.id = ? ORDER BY turns.id
                """, (owner_id, chat_id))
            ]

    def save_turn(
        self, owner_id: str, chat_id: str, turn: ChatTurn, *, file_ids: tuple[str, ...] = (),
        csv_output: tuple[str, str, int] | None = None,
    ) -> int:
        with self._connect() as db:
            turn_id = self._insert_turn(db, owner_id, chat_id, turn)
            if file_ids := file_ids or turn.file_ids:
                db.executemany("INSERT INTO turn_files VALUES (?, ?, ?)",
                               ((chat_id, turn_id, file_id) for file_id in file_ids))
            if csv_output is not None:
                file_id, name, size = csv_output
                db.execute("""
                    INSERT INTO files (id, chat_id, kind, name, format, size_bytes, created_at, origin_turn_id)
                    VALUES (?, ?, 'output', ?, 'csv', ?, ?, ?)
                """, (file_id, chat_id, name, size, datetime.now(timezone.utc).isoformat(), turn_id))
            return turn_id

    @staticmethod
    def _insert_turn(db: sqlite3.Connection, owner_id: str, chat_id: str, turn: ChatTurn) -> int:
        title = " ".join(turn.user.split())[:LIMITS.chat_title_chars]
        updated = db.execute("""
                UPDATE chats SET title = COALESCE(title, ?), updated_at = ?
                WHERE owner_id = ? AND id = ?
        """, (title, datetime.now(timezone.utc).isoformat(), owner_id, chat_id))
        if not updated.rowcount:
            raise sqlite3.IntegrityError("Chat no longer exists.")
        return db.execute("""
            INSERT INTO turns (chat_id, user_text, assistant_text, model, tool_activity, interrupted, request_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            chat_id, turn.user, turn.assistant, turn.model,
            json.dumps(turn.tool_activity, ensure_ascii=False), turn.interrupted, turn.request_id,
        )).lastrowid

    def add_file(
        self, owner_id: str, chat_id: str, file_id: str, kind: str, name: str, format: str,
        size_bytes: int, *, origin_turn_id: int | None = None,
    ) -> bool:
        created_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as db:
            result = db.execute("""
                INSERT INTO files (id, chat_id, kind, name, format, size_bytes, created_at, origin_turn_id)
                SELECT ?, id, ?, ?, ?, ?, ?, ? FROM chats WHERE owner_id = ? AND id = ?
            """, (file_id, kind, name, format, size_bytes, created_at, origin_turn_id, owner_id, chat_id))
            if result.rowcount:
                db.execute("UPDATE chats SET updated_at = ? WHERE id = ?", (created_at, chat_id))
            return bool(result.rowcount)

    def files(self, owner_id: str, chat_id: str) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT files.* FROM files JOIN chats ON chats.id = files.chat_id
                WHERE chats.owner_id = ? AND chats.id = ? ORDER BY files.created_at, files.id
            """, (owner_id, chat_id))]

    def file(self, owner_id: str, chat_id: str, file_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("""
                SELECT files.* FROM files JOIN chats ON chats.id = files.chat_id
                WHERE chats.owner_id = ? AND chats.id = ? AND files.id = ?
            """, (owner_id, chat_id, file_id)).fetchone()
            return dict(row) if row is not None else None

    def file_ids(self) -> set[str]:
        with self._connect() as db:
            return {row["id"] for row in db.execute("SELECT id FROM files")}

    def csv_usage(self) -> list[tuple[str, str, str, str, int]]:
        with self._connect() as db:
            return [tuple(row) for row in db.execute("""
                SELECT files.id, owner_id, chat_id, kind, size_bytes
                FROM files JOIN chats ON files.chat_id = chats.id WHERE files.format = 'csv'
            """)]

    def audio_inputs(self) -> dict[str, tuple[str, str | None]]:
        with self._connect() as db:
            return {row["id"]: (row["owner_id"], row["state"]) for row in db.execute("""
                SELECT audio.id, chats.owner_id, jobs.state
                FROM audio_attachments AS audio JOIN chats ON audio.chat_id = chats.id
                LEFT JOIN transcription_jobs AS jobs ON jobs.attachment_id = audio.id
                WHERE jobs.id IS NULL OR jobs.state IN ('pending', 'submitted')
            """)}

    def discard_unclaimed_audio(self, attachment_id: str) -> bool:
        with self._connect() as db:
            return bool(db.execute("""
                DELETE FROM audio_attachments WHERE id = ?
                AND NOT EXISTS (SELECT 1 FROM transcription_jobs WHERE attachment_id = audio_attachments.id)
            """, (attachment_id,)).rowcount)

    def expired_csv(self, now: int, cutoff: str, busy: set[str]) -> list[str]:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            expired = [row["id"] for row in db.execute("""
                SELECT files.id, files.chat_id FROM files JOIN chats ON files.chat_id = chats.id
                JOIN guests ON chats.owner_id = guests.id
                WHERE files.format = 'csv' AND (guests.expires_at <= ? OR chats.updated_at < ?)
            """, (now, cutoff)) if row["chat_id"] not in busy]
            db.executemany("DELETE FROM files WHERE id = ?", ((file_id,) for file_id in expired))
            return expired

    def add_audio(self, owner_id: str, chat_id: str, attachment_id: str, name: str, duration_ms: int) -> bool:
        with self._connect() as db:
            result = db.execute("""
                INSERT INTO audio_attachments (id, chat_id, name, duration_ms)
                SELECT ?, id, ?, ? FROM chats WHERE owner_id = ? AND id = ?
            """, (attachment_id, name, duration_ms, owner_id, chat_id))
            return bool(result.rowcount)

    def audio(self, owner_id: str, chat_id: str, attachment_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("""
                SELECT audio_attachments.* FROM audio_attachments JOIN chats ON chats.id = audio_attachments.chat_id
                WHERE chats.owner_id = ? AND chats.id = ? AND audio_attachments.id = ?
            """, (owner_id, chat_id, attachment_id)).fetchone()
            return dict(row) if row is not None else None

    def audio_ids(self, chat_id: str) -> list[str]:
        with self._connect() as db:
            return [row["id"] for row in db.execute("SELECT id FROM audio_attachments WHERE chat_id = ?", (chat_id,))]

    def accept_transcription(
        self, owner_id: str, chat_id: str, attachment_id: str, turn: ChatTurn, queue_timeout: float,
    ) -> tuple[str, str, int | None]:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            attachment = db.execute("""
                SELECT jobs.id AS job_id, jobs.state FROM audio_attachments AS audio
                JOIN chats ON chats.id = audio.chat_id
                LEFT JOIN transcription_jobs AS jobs ON jobs.attachment_id = audio.id
                WHERE chats.owner_id = ? AND chats.id = ? AND audio.id = ?
            """, (owner_id, chat_id, attachment_id)).fetchone()
            if attachment is None:
                raise ValueError("Audio attachment not found in this chat.")
            if attachment["job_id"] is not None:
                return attachment["job_id"], attachment["state"], None
            turn_id = self._insert_turn(db, owner_id, chat_id, turn)
            job_id = f"omnichat_{uuid4().hex}"
            now = time()
            db.execute("""
                INSERT INTO transcription_jobs (id, chat_id, attachment_id, turn_id, created_at, queue_deadline)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (job_id, chat_id, attachment_id, turn_id, now, now + queue_timeout))
            return job_id, "pending", turn_id

    def finish_transcription_turn(self, owner_id: str, chat_id: str, turn_id: int, turn: ChatTurn) -> None:
        with self._connect() as db:
            db.execute("""
                UPDATE turns SET assistant_text = ?, tool_activity = ?, interrupted = ?
                WHERE id = ? AND chat_id = ? AND EXISTS (SELECT 1 FROM chats WHERE id = ? AND owner_id = ?)
            """, (turn.assistant, json.dumps(turn.tool_activity, ensure_ascii=False), turn.interrupted,
                  turn_id, chat_id, chat_id, owner_id))

    def transcription_jobs(self, chat_id: str) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT jobs.id, jobs.turn_id, jobs.attachment_id, jobs.state, jobs.error,
                       jobs.summary, jobs.summary_failed, audio.name
                FROM transcription_jobs AS jobs JOIN audio_attachments AS audio ON audio.id = jobs.attachment_id
                WHERE jobs.chat_id = ? ORDER BY jobs.turn_id
            """, (chat_id,))]

    def transcription_job(self, chat_id: str, job_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("""
                SELECT jobs.id, jobs.turn_id, jobs.attachment_id, jobs.state, jobs.error,
                       jobs.summary, jobs.summary_failed, jobs.transcript, audio.name
                FROM transcription_jobs AS jobs JOIN audio_attachments AS audio ON audio.id = jobs.attachment_id
                WHERE jobs.chat_id = ? AND jobs.id = ?
            """, (chat_id, job_id)).fetchone()
            return dict(row) if row is not None else None

    def active_transcriptions(self) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT jobs.id, jobs.attachment_id, jobs.state, jobs.queue_deadline, jobs.run_deadline, audio.duration_ms
                FROM transcription_jobs AS jobs JOIN audio_attachments AS audio ON audio.id = jobs.attachment_id
                WHERE jobs.state IN ('pending', 'submitted') ORDER BY jobs.created_at
            """)]

    def mark_submitted(self, job_id: str, run_deadline: float | None = None) -> None:
        with self._connect() as db:
            db.execute("""
                UPDATE transcription_jobs SET state = 'submitted', run_deadline = COALESCE(run_deadline, ?)
                WHERE id = ? AND state IN ('pending', 'submitted')
            """, (run_deadline, job_id))

    def finish_transcription(self, job_id: str, *, transcript: str | None = None, error: str | None = None) -> None:
        with self._connect() as db:
            db.execute("""
                UPDATE transcription_jobs SET state = ?, transcript = ?, error = ?
                WHERE id = ? AND state IN ('pending', 'submitted')
            """, ("completed" if error is None else "failed", transcript, error, job_id))

    def next_transcript_to_summarize(self) -> dict | None:
        with self._connect() as db:
            row = db.execute("""
                SELECT jobs.id, jobs.transcript, turns.user_text, turns.model
                FROM transcription_jobs AS jobs JOIN turns ON turns.id = jobs.turn_id
                WHERE jobs.state = 'completed' AND jobs.summary IS NULL AND NOT jobs.summary_failed
                ORDER BY jobs.created_at LIMIT 1
            """).fetchone()
            return dict(row) if row is not None else None

    def finish_transcription_summary(self, job_id: str, summary: str | None) -> None:
        with self._connect() as db:
            db.execute("UPDATE transcription_jobs SET summary = ?, summary_failed = ? WHERE id = ?",
                       (summary, summary is None, job_id))

    def delete_chat(self, owner_id: str, chat_id: str) -> list[str] | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            files = [row["id"] for row in db.execute("""
                SELECT files.id FROM files JOIN chats ON chats.id = files.chat_id
                WHERE chats.owner_id = ? AND chats.id = ?
            """, (owner_id, chat_id))]
            result = db.execute("DELETE FROM chats WHERE owner_id = ? AND id = ?", (owner_id, chat_id))
            return files if result.rowcount else None
