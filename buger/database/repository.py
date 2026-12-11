"""Repository layer encapsulating all SQLite operations for Buger."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from buger.core.models import (
    VALID_GROUP_STATUSES,
    VALID_SEVERITIES,
    DatabaseStats,
    ErrorGroup,
    ErrorOccurrence,
    ErrorRecord,
    MonitoredSource,
    RecordedErrorResult,
    format_utc_iso,
    parse_utc_iso,
    utc_now,
)
from buger.database.connection import transaction


def _row_to_group(row: sqlite3.Row) -> ErrorGroup:
    """Map a SQLite row from `error_groups` to an ErrorGroup model."""
    return ErrorGroup(
        id=int(row["id"]),
        fingerprint=str(row["fingerprint"]),
        error_type=str(row["error_type"]),
        normalized_message=str(row["normalized_message"]),
        project=str(row["project"]),
        module=row["module"],
        first_seen_at=parse_utc_iso(str(row["first_seen_at"])),
        last_seen_at=parse_utc_iso(str(row["last_seen_at"])),
        occurrence_count=int(row["occurrence_count"]),
        status=str(row["status"]),
    )


def _row_to_occurrence(row: sqlite3.Row) -> ErrorOccurrence:
    """Map a SQLite row from `error_occurrences` to an ErrorOccurrence model."""
    return ErrorOccurrence(
        id=int(row["id"]),
        error_group_id=int(row["error_group_id"]),
        error_uid=str(row["error_uid"]),
        timestamp=parse_utc_iso(str(row["timestamp"])),
        original_message=str(row["original_message"]),
        traceback=row["traceback"],
        process_id=row["process_id"],
        process_name=row["process_name"],
        source=str(row["source"]),
        severity=str(row["severity"]),
        language=row["language"],
        file_path=row["file_path"],
        function_name=row["function_name"],
        line_number=row["line_number"],
    )


def _row_to_monitored_source(row: sqlite3.Row) -> MonitoredSource:
    """Map a SQLite row from `monitored_sources` to a MonitoredSource model."""
    return MonitoredSource(
        id=int(row["id"]),
        source_type=str(row["source_type"]),
        target=str(row["target"]),
        project=str(row["project"]),
        last_offset=int(row["last_offset"]),
        last_file_id=row["last_file_id"],
        enabled=bool(row["enabled"]),
        created_at=parse_utc_iso(str(row["created_at"])),
        updated_at=parse_utc_iso(str(row["updated_at"])),
    )


def _validate_pagination(limit: int, offset: int) -> None:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if offset < 0:
        raise ValueError("offset must be >= 0")


def _build_group_where(
    *,
    project: str | None = None,
    status: str | None = None,
    error_type: str | None = None,
    severity: str | None = None,
) -> tuple[str, list[object]]:
    """Build parameterized WHERE clause and bind values for error_groups queries."""
    clauses: list[str] = []
    params: list[object] = []

    if project is not None:
        clauses.append("g.project = ?")
        params.append(project)
    if status is not None:
        normalized_status = status.strip().lower()
        if normalized_status not in VALID_GROUP_STATUSES:
            raise ValueError(
                f"Invalid status {status!r}; expected one of {VALID_GROUP_STATUSES}"
            )
        clauses.append("g.status = ?")
        params.append(normalized_status)
    if error_type is not None:
        clauses.append("g.error_type = ?")
        params.append(error_type)
    if severity is not None:
        normalized_severity = severity.strip().upper()
        if normalized_severity not in VALID_SEVERITIES:
            raise ValueError(
                f"Invalid severity {severity!r}; expected one of {VALID_SEVERITIES}"
            )
        clauses.append(
            "EXISTS (SELECT 1 FROM error_occurrences o "
            "WHERE o.error_group_id = g.id AND o.severity = ?)"
        )
        params.append(normalized_severity)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


class ErrorRepository:
    """Data-access repository for error groups and occurrences."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def record_error(self, record: ErrorRecord) -> RecordedErrorResult:
        """Persist an error occurrence and upsert its parent error group atomically."""
        ts_iso = format_utc_iso(record.timestamp)
        normalized_msg = (
            record.normalized_message
            if record.normalized_message is not None
            else record.original_message
        )

        with transaction(self._conn, immediate=True):
            existing = self._conn.execute(
                "SELECT id FROM error_groups WHERE fingerprint = ?;",
                (record.fingerprint,),
            ).fetchone()

            if existing is None:
                group_cursor = self._conn.execute(
                    """
                    INSERT INTO error_groups (
                        fingerprint,
                        error_type,
                        normalized_message,
                        project,
                        module,
                        first_seen_at,
                        last_seen_at,
                        occurrence_count,
                        status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'open');
                    """,
                    (
                        record.fingerprint,
                        record.error_type,
                        normalized_msg,
                        record.project,
                        record.module,
                        ts_iso,
                        ts_iso,
                    ),
                )
                group_id = int(group_cursor.lastrowid)
                is_new_group = True
            else:
                group_id = int(existing["id"])
                is_new_group = False
                self._conn.execute(
                    """
                    UPDATE error_groups
                    SET
                        first_seen_at = CASE WHEN ? < first_seen_at THEN ? ELSE first_seen_at END,
                        last_seen_at = CASE WHEN ? > last_seen_at THEN ? ELSE last_seen_at END,
                        occurrence_count = occurrence_count + 1,
                        module = COALESCE(module, ?),
                        status = CASE WHEN status = 'resolved' THEN 'open' ELSE status END
                    WHERE id = ?;
                    """,
                    (ts_iso, ts_iso, ts_iso, ts_iso, record.module, group_id),
                )

            occ_cursor = self._conn.execute(
                """
                INSERT INTO error_occurrences (
                    error_group_id,
                    error_uid,
                    timestamp,
                    original_message,
                    traceback,
                    process_id,
                    process_name,
                    source,
                    severity,
                    language,
                    file_path,
                    function_name,
                    line_number
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    group_id,
                    record.error_uid,
                    ts_iso,
                    record.original_message,
                    record.traceback,
                    record.process_id,
                    record.process_name,
                    record.source,
                    record.severity,
                    record.language,
                    record.file_path,
                    record.function_name,
                    record.line_number,
                ),
            )
            occurrence_id = int(occ_cursor.lastrowid)

        return RecordedErrorResult(
            group_id=group_id,
            occurrence_id=occurrence_id,
            error_uid=record.error_uid,
            is_new_group=is_new_group,
        )

    def get_group_by_id(self, group_id: int) -> ErrorGroup | None:
        """Fetch a single error group by primary key."""
        row = self._conn.execute(
            """
            SELECT
                id, fingerprint, error_type, normalized_message, project,
                module, first_seen_at, last_seen_at, occurrence_count, status
            FROM error_groups
            WHERE id = ?;
            """,
            (group_id,),
        ).fetchone()
        return _row_to_group(row) if row is not None else None

    def get_group_by_fingerprint(self, fingerprint: str) -> ErrorGroup | None:
        """Fetch a single error group by its unique fingerprint."""
        row = self._conn.execute(
            """
            SELECT
                id, fingerprint, error_type, normalized_message, project,
                module, first_seen_at, last_seen_at, occurrence_count, status
            FROM error_groups
            WHERE fingerprint = ?;
            """,
            (fingerprint,),
        ).fetchone()
        return _row_to_group(row) if row is not None else None

    def list_error_groups(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        project: str | None = None,
        status: str | None = None,
        error_type: str | None = None,
        severity: str | None = None,
    ) -> list[ErrorGroup]:
        """List recurring error groups ordered by most recently seen first."""
        _validate_pagination(limit, offset)
        where_sql, params = _build_group_where(
            project=project,
            status=status,
            error_type=error_type,
            severity=severity,
        )
        sql = f"""
            SELECT
                g.id, g.fingerprint, g.error_type, g.normalized_message, g.project,
                g.module, g.first_seen_at, g.last_seen_at, g.occurrence_count, g.status
            FROM error_groups g
            {where_sql}
            ORDER BY g.last_seen_at DESC, g.id DESC
            LIMIT ? OFFSET ?;
        """
        rows = self._conn.execute(sql, (*params, limit, offset)).fetchall()
        return [_row_to_group(row) for row in rows]

    def count_error_groups(
        self,
        *,
        project: str | None = None,
        status: str | None = None,
        error_type: str | None = None,
        severity: str | None = None,
    ) -> int:
        """Return total count of error groups matching optional filters."""
        where_sql, params = _build_group_where(
            project=project,
            status=status,
            error_type=error_type,
            severity=severity,
        )
        sql = f"SELECT COUNT(*) AS cnt FROM error_groups g {where_sql};"
        row = self._conn.execute(sql, params).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def get_occurrence_by_id(self, occurrence_id: int) -> ErrorOccurrence | None:
        """Fetch a single occurrence by primary key."""
        row = self._conn.execute(
            """
            SELECT
                id, error_group_id, error_uid, timestamp, original_message,
                traceback, process_id, process_name, source, severity,
                language, file_path, function_name, line_number
            FROM error_occurrences
            WHERE id = ?;
            """,
            (occurrence_id,),
        ).fetchone()
        return _row_to_occurrence(row) if row is not None else None

    def list_occurrences_for_group(
        self,
        group_id: int,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ErrorOccurrence]:
        """List individual occurrences belonging to a group, newest first."""
        _validate_pagination(limit, offset)
        rows = self._conn.execute(
            """
            SELECT
                id, error_group_id, error_uid, timestamp, original_message,
                traceback, process_id, process_name, source, severity,
                language, file_path, function_name, line_number
            FROM error_occurrences
            WHERE error_group_id = ?
            ORDER BY timestamp DESC, id DESC
            LIMIT ? OFFSET ?;
            """,
            (group_id, limit, offset),
        ).fetchall()
        return [_row_to_occurrence(row) for row in rows]

    def count_occurrences_for_group(self, group_id: int) -> int:
        """Return the number of recorded occurrences for a group."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM error_occurrences WHERE error_group_id = ?;",
            (group_id,),
        ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def list_recent_occurrences(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        after_id: int | None = None,
        project: str | None = None,
        severity: str | None = None,
    ) -> list[ErrorOccurrence]:
        """List recent occurrences or incrementally fetch occurrences after an ID."""
        _validate_pagination(limit, offset)
        clauses: list[str] = []
        params: list[object] = []

        if after_id is not None:
            clauses.append("o.id > ?")
            params.append(after_id)
        if project is not None:
            clauses.append("g.project = ?")
            params.append(project)
        if severity is not None:
            normalized_severity = severity.strip().upper()
            if normalized_severity not in VALID_SEVERITIES:
                raise ValueError(
                    f"Invalid severity {severity!r}; expected one of {VALID_SEVERITIES}"
                )
            clauses.append("o.severity = ?")
            params.append(normalized_severity)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        join_sql = (
            "INNER JOIN error_groups g ON g.id = o.error_group_id"
            if project is not None
            else ""
        )

        if after_id is not None:
            order_sql = "ORDER BY o.id ASC LIMIT ?"
            query_params: tuple[object, ...] = (*params, limit)
        else:
            order_sql = "ORDER BY o.timestamp DESC, o.id DESC LIMIT ? OFFSET ?"
            query_params = (*params, limit, offset)

        sql = f"""
            SELECT
                o.id, o.error_group_id, o.error_uid, o.timestamp, o.original_message,
                o.traceback, o.process_id, o.process_name, o.source, o.severity,
                o.language, o.file_path, o.function_name, o.line_number
            FROM error_occurrences o
            {join_sql}
            {where_sql}
            {order_sql};
        """
        rows = self._conn.execute(sql, query_params).fetchall()
        return [_row_to_occurrence(row) for row in rows]

    def update_group_status(self, group_id: int, status: str) -> bool:
        """Update the lifecycle status ('open', 'resolved', 'ignored') of an error group."""
        normalized_status = status.strip().lower()
        if normalized_status not in VALID_GROUP_STATUSES:
            raise ValueError(
                f"Invalid status {status!r}; expected one of {VALID_GROUP_STATUSES}"
            )

        with transaction(self._conn, immediate=True):
            cursor = self._conn.execute(
                "UPDATE error_groups SET status = ? WHERE id = ?;",
                (normalized_status, group_id),
            )
            return cursor.rowcount > 0

    def get_database_stats(self) -> DatabaseStats:
        """Compute summary statistics using SQL aggregations."""
        group_row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_groups,
                COALESCE(SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END), 0) AS open_groups,
                COALESCE(SUM(CASE WHEN status = 'resolved' THEN 1 ELSE 0 END), 0) AS resolved_groups,
                COALESCE(SUM(CASE WHEN status = 'ignored' THEN 1 ELSE 0 END), 0) AS ignored_groups,
                COUNT(DISTINCT project) AS distinct_projects
            FROM error_groups;
            """
        ).fetchone()
        occ_row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_occurrences,
                MAX(timestamp) AS latest_occurrence_at
            FROM error_occurrences;
            """
        ).fetchone()

        latest_raw = occ_row["latest_occurrence_at"] if occ_row is not None else None
        return DatabaseStats(
            total_groups=int(group_row["total_groups"]),
            open_groups=int(group_row["open_groups"]),
            resolved_groups=int(group_row["resolved_groups"]),
            ignored_groups=int(group_row["ignored_groups"]),
            total_occurrences=int(occ_row["total_occurrences"]),
            distinct_projects=int(group_row["distinct_projects"]),
            latest_occurrence_at=(
                parse_utc_iso(str(latest_raw)) if latest_raw is not None else None
            ),
        )

    def register_log_source(
        self,
        log_path: Path | str,
        *,
        project: str = "default",
        initial_offset: int = 0,
        initial_file_id: str | None = None,
    ) -> MonitoredSource:
        """Register or re-enable a log file path for background monitoring."""
        if initial_offset < 0:
            raise ValueError("initial_offset must be >= 0")

        resolved_target = str(Path(log_path).expanduser().resolve())
        clean_project = project.strip() or "default"
        now_iso = format_utc_iso(utc_now())

        with transaction(self._conn, immediate=True):
            self._conn.execute(
                """
                INSERT INTO monitored_sources (
                    source_type, target, project, last_offset, last_file_id,
                    enabled, created_at, updated_at
                )
                VALUES ('log_file', ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(target) DO UPDATE SET
                    project = excluded.project,
                    enabled = 1,
                    updated_at = excluded.updated_at;
                """,
                (
                    resolved_target,
                    clean_project,
                    initial_offset,
                    initial_file_id,
                    now_iso,
                    now_iso,
                ),
            )
            row = self._conn.execute(
                """
                SELECT
                    id, source_type, target, project, last_offset, last_file_id,
                    enabled, created_at, updated_at
                FROM monitored_sources
                WHERE target = ?;
                """,
                (resolved_target,),
            ).fetchone()
        assert row is not None
        return _row_to_monitored_source(row)

    def list_enabled_log_sources(self) -> list[MonitoredSource]:
        """Return all enabled log file sources configured for monitoring."""
        rows = self._conn.execute(
            """
            SELECT
                id, source_type, target, project, last_offset, last_file_id,
                enabled, created_at, updated_at
            FROM monitored_sources
            WHERE enabled = 1 AND source_type = 'log_file'
            ORDER BY id ASC;
            """
        ).fetchall()
        return [_row_to_monitored_source(row) for row in rows]

    def update_log_source_cursor(
        self,
        source_id: int,
        last_offset: int,
        last_file_id: str | None,
    ) -> None:
        """Persist byte offset and file identity for a monitored log source."""
        if last_offset < 0:
            raise ValueError("last_offset must be >= 0")
        now_iso = format_utc_iso(utc_now())
        with transaction(self._conn, immediate=True):
            self._conn.execute(
                """
                UPDATE monitored_sources
                SET last_offset = ?, last_file_id = ?, updated_at = ?
                WHERE id = ?;
                """,
                (last_offset, last_file_id, now_iso, source_id),
            )

    def disable_log_source(self, log_path: Path | str) -> bool:
        """Disable monitoring for a previously registered log file."""
        resolved_target = str(Path(log_path).expanduser().resolve())
        now_iso = format_utc_iso(utc_now())
        with transaction(self._conn, immediate=True):
            cursor = self._conn.execute(
                """
                UPDATE monitored_sources
                SET enabled = 0, updated_at = ?
                WHERE target = ? AND enabled = 1;
                """,
                (now_iso, resolved_target),
            )
            return cursor.rowcount > 0
