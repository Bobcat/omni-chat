"""Run once, with OmniChat stopped, on a pre-settings chat database."""

import argparse
from contextlib import closing
import fcntl
import os
from pathlib import Path
import sqlite3

from app.config import TOOL_HISTORY_MODE


def upgrade(database: Path) -> None:
    path = database.expanduser().resolve(strict=True)
    flags = os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(str(path) + ".lock", flags, 0o600), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # SQLite requires a literal default. The server validates the four modes at startup.
            db.execute(f"ALTER TABLE chats ADD COLUMN tool_history_mode TEXT NOT NULL DEFAULT '{TOOL_HISTORY_MODE}'")
            db.execute("ALTER TABLE chats ADD COLUMN transcript_access INTEGER NOT NULL DEFAULT 1")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    upgrade(parser.parse_args().database)
