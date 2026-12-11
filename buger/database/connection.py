"""SQLite connection factory, transaction helper, and initialization for Buger."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator

from buger.database.schema import apply_schema


class DatabaseError(Exception):
    """Base exception for Buger database failures."""


class DatabaseIntegrityError(DatabaseError):
    """Raised when SQLite reports database corruption or failed integrity checks."""


def create_connection(
    db_path: Path | str,
    *,
    busy_timeout_ms: int = 5000,
) -> sqlite3.Connection:
    """Open a configured SQLite connection with WAL mode and foreign keys enabled."""
    target = str(db_path)
    is_memory = target == ":memory:" or target.startswith("file::memory:")

    if not is_memory:
        Path(target).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        target,
        timeout=max(busy_timeout_ms, 0) / 1000.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)};")
        if not is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
    except Exception:
        conn.close()
        raise

    return conn


def check_integrity(conn: sqlite3.Connection) -> tuple[bool, list[str]]:
    """Run SQLite quick_check and return (is_ok, result_messages)."""
    rows = conn.execute("PRAGMA quick_check;").fetchall()
    messages = [str(row[0]) for row in rows]
    is_ok = messages == ["ok"]
    return is_ok, messages


@contextmanager
def transaction(
    conn: sqlite3.Connection,
    *,
    immediate: bool = True,
) -> Iterator[sqlite3.Connection]:
    """Execute a block inside an explicit SQLite transaction or savepoint."""
    if conn.in_transaction:
        savepoint_name = "buger_sp"
        conn.execute(f"SAVEPOINT {savepoint_name};")
        try:
            yield conn
        except Exception:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name};")
            conn.execute(f"RELEASE SAVEPOINT {savepoint_name};")
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint_name};")
        return

    begin_sql = "BEGIN IMMEDIATE;" if immediate else "BEGIN;"
    conn.execute(begin_sql)
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    else:
        conn.execute("COMMIT;")


def initialize_database(
    db_path: Path | str,
    *,
    busy_timeout_ms: int = 5000,
    verify_integrity: bool = True,
) -> sqlite3.Connection:
    """Open the SQLite database, verify integrity, apply schema, and return connection."""
    conn = create_connection(db_path, busy_timeout_ms=busy_timeout_ms)
    try:
        if verify_integrity:
            is_ok, messages = check_integrity(conn)
            if not is_ok:
                raise DatabaseIntegrityError(
                    f"SQLite integrity check failed for {db_path}: {'; '.join(messages)}"
                )
        with transaction(conn, immediate=True):
            apply_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn
