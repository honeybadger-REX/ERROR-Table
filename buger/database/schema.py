"""SQLite schema definition and initialization statements for Buger."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = "1"

TABLES_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS error_groups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fingerprint TEXT NOT NULL UNIQUE,
        error_type TEXT NOT NULL,
        normalized_message TEXT NOT NULL,
        project TEXT NOT NULL DEFAULT 'default',
        module TEXT,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        occurrence_count INTEGER NOT NULL DEFAULT 1 CHECK (occurrence_count >= 1),
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'ignored'))
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS error_occurrences (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        error_group_id INTEGER NOT NULL,
        error_uid TEXT NOT NULL UNIQUE,
        timestamp TEXT NOT NULL,
        original_message TEXT NOT NULL,
        traceback TEXT,
        process_id INTEGER,
        process_name TEXT,
        source TEXT NOT NULL,
        severity TEXT NOT NULL CHECK (severity IN ('WARNING', 'ERROR', 'CRITICAL')),
        language TEXT,
        file_path TEXT,
        function_name TEXT,
        line_number INTEGER CHECK (line_number IS NULL OR line_number >= 0),
        FOREIGN KEY (error_group_id) REFERENCES error_groups(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS monitored_sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_type TEXT NOT NULL CHECK (source_type IN ('log_file')),
        target TEXT NOT NULL UNIQUE,
        project TEXT NOT NULL DEFAULT 'default',
        last_offset INTEGER NOT NULL DEFAULT 0 CHECK (last_offset >= 0),
        last_file_id TEXT,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
)

INDEXES_DDL: tuple[str, ...] = (
    # error_groups indexes (fingerprint already has a UNIQUE autoindex)
    """
    CREATE INDEX IF NOT EXISTS idx_error_groups_last_seen
    ON error_groups (last_seen_at DESC, id DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_error_groups_project_last_seen
    ON error_groups (project, last_seen_at DESC, id DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_error_groups_status_last_seen
    ON error_groups (status, last_seen_at DESC, id DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_error_groups_error_type
    ON error_groups (error_type);
    """,
    # error_occurrences indexes (error_uid already has a UNIQUE autoindex)
    """
    CREATE INDEX IF NOT EXISTS idx_error_occurrences_group_ts
    ON error_occurrences (error_group_id, timestamp DESC, id DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_error_occurrences_timestamp
    ON error_occurrences (timestamp DESC, id DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_error_occurrences_process_id
    ON error_occurrences (process_id);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_error_occurrences_severity
    ON error_occurrences (severity);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_error_occurrences_source
    ON error_occurrences (source);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_monitored_sources_enabled
    ON monitored_sources (enabled, source_type);
    """,
)


def apply_schema(conn: sqlite3.Connection) -> None:
    """Create tables, indexes, and schema metadata if they do not exist."""
    cursor = conn.cursor()
    for ddl in TABLES_DDL:
        cursor.execute(ddl)
    for ddl in INDEXES_DDL:
        cursor.execute(ddl)
    cursor.execute(
        """
        INSERT INTO schema_meta (key, value)
        VALUES ('schema_version', ?)
        ON CONFLICT(key) DO NOTHING;
        """,
        (SCHEMA_VERSION,),
    )
    cursor.close()
