"""Offline upgrade of legacy chat turns. Run with the OmniChat service stopped."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from app.conversation.store import lock_store


def convert(row: sqlite3.Row) -> tuple:
    messages = [{"role": "user", "content": row["user_text"]}]
    text = row["assistant_text"]
    outcomes = json.loads(row["tool_outcomes"])
    rounds = []
    offset = 0
    for batch in json.loads(row["tool_rounds"]):
        size = batch["text_length"]
        separator = batch["separator_length"]
        if not 0 <= size <= len(text) or separator not in (0, 1, 2):
            raise ValueError("Invalid assistant message boundary.")
        number = batch["number"]
        calls = batch["calls"]
        results = batch["results"]
        rounds.append({"number": number, "message": len(messages)})
        messages.append({"role": "assistant", "content": text[:size], "tool_calls": calls})
        text = text[size + separator:]
        if results and len(results) != len(calls):
            raise ValueError("Tool results do not match their calls.")
        for i, call in enumerate(calls):
            outcomes[offset].update(call_id=call["id"], round=number)
            offset += 1
            if results:
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": results[i]})
    if text or not rounds:
        messages.append({"role": "assistant", "content": text})
    return (json.dumps(messages, ensure_ascii=False), json.dumps(rounds), json.dumps(outcomes),
            "interrupted" if row["interrupted"] else "completed", row["id"])


def verify(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("The chat database failed integrity checks.")


def upgrade(path: Path) -> None:
    path = path.expanduser().resolve(strict=True)
    backup = path.with_name(path.name + ".before-transcript")
    with lock_store(path), closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(turns)")}
        converted = "messages" in columns
        if not converted and not {"user_text", "assistant_text", "interrupted"} <= columns:
            raise ValueError("Unrecognized chat database.")
        verify(db)
        if backup.exists():
            raise FileExistsError(
                f"Backup still present at {backup}. Check the database and backup before removing it and retrying."
            )
        if converted:
            return
        backup.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
            verify(copy)
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if "model" not in {r["name"] for r in db.execute("PRAGMA table_info(chats)")}:
                        db.execute("ALTER TABLE chats ADD COLUMN model TEXT")
                    if "request_id" not in columns:
                        db.execute("ALTER TABLE turns ADD COLUMN request_id TEXT")
                    for name in ("tool_outcomes", "tool_rounds", "messages", "rounds"):
                        if name not in columns:
                            db.execute(f"ALTER TABLE turns ADD COLUMN {name} TEXT NOT NULL DEFAULT '[]'")
                    db.execute("ALTER TABLE turns ADD COLUMN status TEXT NOT NULL DEFAULT 'completed'")
                    db.execute("ALTER TABLE turns ADD COLUMN mode TEXT")
                    db.execute("ALTER TABLE turns ADD COLUMN error_code TEXT")
                    for row in db.execute("SELECT * FROM turns ORDER BY id"):
                        db.execute("UPDATE turns SET messages=?, rounds=?, tool_outcomes=?, status=? WHERE id=?",
                                   convert(row))
                    # Preserve the table identity and all incoming composite foreign keys.
                    for name in ("user_text", "assistant_text", "tool_rounds", "interrupted"):
                        db.execute(f"ALTER TABLE turns DROP COLUMN {name}")
                    verify(db)
                verify(db)
            except Exception:
                copy.backup(db)
                verify(db)
                backup.unlink()
                raise
        backup.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    try:
        upgrade(parser.parse_args().database)
    except FileExistsError as exc:
        parser.error(str(exc))
