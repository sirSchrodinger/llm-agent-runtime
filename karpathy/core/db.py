"""DB access — sqlite with migration runner.

Sync API for CLI / Faz 0. Async wrapper (aiosqlite) added in Faz 2 when
the async event bus needs it. Same connection string, same schema.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DB_PATH = ROOT / "karpathy.db"
MIGRATIONS_DIR = ROOT / "migrations"


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("PRAGMA journal_mode = WAL")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def current_version() -> int:
    if not DB_PATH.exists():
        return 0
    try:
        with conn() as c:
            row = c.execute(
                "SELECT MAX(version) AS v FROM schema_version"
            ).fetchone()
            return row["v"] or 0
    except sqlite3.OperationalError:
        return 0


def init() -> int:
    """Run pending migrations. Returns the new schema version."""
    pending = sorted(MIGRATIONS_DIR.glob("[0-9]*.sql"))
    if not pending:
        raise RuntimeError(f"no migrations found in {MIGRATIONS_DIR}")
    applied = current_version()
    for path in pending:
        version = int(path.name.split("_", 1)[0])
        if version <= applied:
            continue
        sql = path.read_text()
        c = sqlite3.connect(DB_PATH)
        try:
            c.executescript(sql)
            c.commit()
        finally:
            c.close()
    return current_version()
