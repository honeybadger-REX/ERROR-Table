"""Unit tests for SQLite schema, indexing, connection, and repository operations."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from buger.core.models import ErrorRecord
from buger.database.connection import (
    DatabaseIntegrityError,
    check_integrity,
    initialize_database,
    transaction,
)
from buger.database.repository import ErrorRepository


def _make_record(
    *,
    fingerprint: str = "fp-1",
    error_type: str = "ValueError",
    original_message: str = "invalid value 42",
    normalized_message: str = "invalid value <num>",
    project: str = "Project-A",
    module: str | None = "auth.py",
    severity: str = "ERROR",
    source: str = "python_logging",
    timestamp: datetime | None = None,
    traceback: str | None = "Traceback (most recent call last):\n  ...",
    process_id: int | None = 1001,
    process_name: str | None = "python.exe",
) -> ErrorRecord:
    return ErrorRecord(
        fingerprint=fingerprint,
        error_type=error_type,
        original_message=original_message,
        normalized_message=normalized_message,
        project=project,
        module=module,
        severity=severity,
        source=source,
        timestamp=timestamp or datetime(2026, 6, 1, 9, 30, 0, tzinfo=timezone.utc),
        traceback=traceback,
        process_id=process_id,
        process_name=process_name,
        language="python",
        file_path=f"/app/{module}" if module else None,
        function_name="run",
        line_number=17,
    )


class TestDatabaseInitialization(unittest.TestCase):
    def test_schema_wal_foreign_keys_and_indexes_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested" / "buger.db"
            conn = initialize_database(db_path)
            try:
                is_ok, messages = check_integrity(conn)
                self.assertTrue(is_ok, messages)

                journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                self.assertEqual(str(journal_mode).lower(), "wal")

                fk_enabled = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
                self.assertEqual(fk_enabled, 1)

                tables = {
                    row["name"]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table';"
                    ).fetchall()
                }
                self.assertTrue(
                    {"schema_meta", "error_groups", "error_occurrences"}.issubset(tables)
                )

                indexes = {
                    row["name"]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index';"
                    ).fetchall()
                }
                expected_indexes = {
                    "idx_error_groups_last_seen",
                    "idx_error_groups_project_last_seen",
                    "idx_error_groups_status_last_seen",
                    "idx_error_groups_error_type",
                    "idx_error_occurrences_group_ts",
                    "idx_error_occurrences_timestamp",
                    "idx_error_occurrences_process_id",
                    "idx_error_occurrences_severity",
                    "idx_error_occurrences_source",
                }
                self.assertTrue(expected_indexes.issubset(indexes))
            finally:
                conn.close()

    def test_corrupted_database_raises_integrity_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "corrupt.db"
            db_path.write_bytes(b"not a valid sqlite database header" * 16)
            with self.assertRaises((DatabaseIntegrityError, sqlite3.DatabaseError)):
                initialize_database(db_path)

    def test_query_plans_use_indexes(self) -> None:
        conn = initialize_database(":memory:")
        try:
            repo = ErrorRepository(conn)
            base_ts = datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc)
            for idx in range(5):
                repo.record_error(
                    _make_record(
                        fingerprint=f"fp-{idx}",
                        project="Project-A" if idx % 2 == 0 else "Project-B",
                        timestamp=base_ts + timedelta(minutes=idx),
                    )
                )

            plan_default = [
                row["detail"]
                for row in conn.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT g.id FROM error_groups g
                    ORDER BY g.last_seen_at DESC, g.id DESC
                    LIMIT 20 OFFSET 0;
                    """
                ).fetchall()
            ]
            self.assertTrue(
                any("idx_error_groups_last_seen" in detail for detail in plan_default),
                plan_default,
            )

            plan_project = [
                row["detail"]
                for row in conn.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT g.id FROM error_groups g
                    WHERE g.project = ?
                    ORDER BY g.last_seen_at DESC, g.id DESC
                    LIMIT 20 OFFSET 0;
                    """,
                    ("Project-A",),
                ).fetchall()
            ]
            self.assertTrue(
                any(
                    "idx_error_groups_project_last_seen" in detail
                    for detail in plan_project
                ),
                plan_project,
            )

            plan_occurrences = [
                row["detail"]
                for row in conn.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT id FROM error_occurrences
                    WHERE error_group_id = ?
                    ORDER BY timestamp DESC, id DESC
                    LIMIT 50 OFFSET 0;
                    """,
                    (1,),
                ).fetchall()
            ]
            self.assertTrue(
                any(
                    "idx_error_occurrences_group_ts" in detail
                    for detail in plan_occurrences
                ),
                plan_occurrences,
            )
        finally:
            conn.close()


class TestErrorRepository(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = initialize_database(":memory:")
        self.repo = ErrorRepository(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def test_record_error_groups_duplicates_and_preserves_all_occurrences(self) -> None:
        t1 = datetime(2026, 6, 1, 9, 30, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 6, 1, 9, 35, 0, tzinfo=timezone.utc)
        t0 = datetime(2026, 6, 1, 9, 25, 0, tzinfo=timezone.utc)

        res1 = self.repo.record_error(
            _make_record(
                fingerprint="fp-dup",
                original_message="invalid value 1",
                timestamp=t1,
                process_id=101,
            )
        )
        res2 = self.repo.record_error(
            _make_record(
                fingerprint="fp-dup",
                original_message="invalid value 2",
                timestamp=t2,
                process_id=202,
            )
        )
        # Out-of-order earlier timestamp should adjust first_seen_at without moving last_seen_at back
        res3 = self.repo.record_error(
            _make_record(
                fingerprint="fp-dup",
                original_message="invalid value 0",
                timestamp=t0,
                process_id=303,
            )
        )

        self.assertTrue(res1.is_new_group)
        self.assertFalse(res2.is_new_group)
        self.assertFalse(res3.is_new_group)
        self.assertEqual(res1.group_id, res2.group_id)
        self.assertEqual(res2.group_id, res3.group_id)

        group = self.repo.get_group_by_id(res1.group_id)
        self.assertIsNotNone(group)
        assert group is not None
        self.assertEqual(group.occurrence_count, 3)
        self.assertEqual(group.first_seen_at, t0)
        self.assertEqual(group.last_seen_at, t2)
        self.assertEqual(group.status, "open")

        occurrences = self.repo.list_occurrences_for_group(group.id)
        self.assertEqual(len(occurrences), 3)
        self.assertEqual(
            [occ.original_message for occ in occurrences],
            ["invalid value 2", "invalid value 1", "invalid value 0"],
        )
        self.assertEqual([occ.process_id for occ in occurrences], [202, 101, 303])

    def test_resolved_group_reopens_on_new_occurrence_but_ignored_stays_ignored(self) -> None:
        t1 = datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 6, 1, 9, 5, 0, tzinfo=timezone.utc)

        res_resolved = self.repo.record_error(_make_record(fingerprint="fp-res", timestamp=t1))
        self.assertTrue(self.repo.update_group_status(res_resolved.group_id, "resolved"))
        self.repo.record_error(_make_record(fingerprint="fp-res", timestamp=t2))
        reopened = self.repo.get_group_by_id(res_resolved.group_id)
        assert reopened is not None
        self.assertEqual(reopened.status, "open")

        res_ignored = self.repo.record_error(_make_record(fingerprint="fp-ign", timestamp=t1))
        self.assertTrue(self.repo.update_group_status(res_ignored.group_id, "ignored"))
        self.repo.record_error(_make_record(fingerprint="fp-ign", timestamp=t2))
        still_ignored = self.repo.get_group_by_id(res_ignored.group_id)
        assert still_ignored is not None
        self.assertEqual(still_ignored.status, "ignored")

    def test_list_error_groups_ordering_filtering_and_pagination(self) -> None:
        base = datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc)
        self.repo.record_error(
            _make_record(
                fingerprint="fp-a",
                error_type="TypeError",
                project="Project-A",
                severity="ERROR",
                timestamp=base + timedelta(minutes=1),
            )
        )
        res_b = self.repo.record_error(
            _make_record(
                fingerprint="fp-b",
                error_type="ValueError",
                project="Project-B",
                severity="CRITICAL",
                timestamp=base + timedelta(minutes=3),
            )
        )
        self.repo.record_error(
            _make_record(
                fingerprint="fp-c",
                error_type="RuntimeError",
                project="Project-A",
                severity="WARNING",
                timestamp=base + timedelta(minutes=2),
            )
        )
        self.repo.update_group_status(res_b.group_id, "resolved")

        all_groups = self.repo.list_error_groups(limit=10, offset=0)
        self.assertEqual(
            [g.error_type for g in all_groups],
            ["ValueError", "RuntimeError", "TypeError"],
        )

        page_2 = self.repo.list_error_groups(limit=1, offset=1)
        self.assertEqual(len(page_2), 1)
        self.assertEqual(page_2[0].error_type, "RuntimeError")

        proj_a = self.repo.list_error_groups(project="Project-A")
        self.assertEqual([g.error_type for g in proj_a], ["RuntimeError", "TypeError"])
        self.assertEqual(self.repo.count_error_groups(project="Project-A"), 2)

        resolved_only = self.repo.list_error_groups(status="resolved")
        self.assertEqual([g.fingerprint for g in resolved_only], ["fp-b"])

        critical_only = self.repo.list_error_groups(severity="CRITICAL")
        self.assertEqual([g.fingerprint for g in critical_only], ["fp-b"])

        with self.assertRaises(ValueError):
            self.repo.list_error_groups(limit=0)
        with self.assertRaises(ValueError):
            self.repo.list_error_groups(offset=-1)
        with self.assertRaises(ValueError):
            self.repo.list_error_groups(status="unknown")

    def test_recent_occurrences_and_incremental_after_id(self) -> None:
        base = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
        r1 = self.repo.record_error(
            _make_record(fingerprint="fp-1", project="P1", timestamp=base)
        )
        r2 = self.repo.record_error(
            _make_record(
                fingerprint="fp-2",
                project="P2",
                severity="CRITICAL",
                timestamp=base + timedelta(seconds=10),
            )
        )
        r3 = self.repo.record_error(
            _make_record(
                fingerprint="fp-1",
                project="P1",
                timestamp=base + timedelta(seconds=20),
            )
        )

        new_after_first = self.repo.list_recent_occurrences(after_id=r1.occurrence_id)
        self.assertEqual(
            [occ.id for occ in new_after_first],
            [r2.occurrence_id, r3.occurrence_id],
        )

        p1_recent = self.repo.list_recent_occurrences(project="P1")
        self.assertEqual(len(p1_recent), 2)
        self.assertEqual(p1_recent[0].id, r3.occurrence_id)

    def test_foreign_key_cascade_and_transaction_rollback(self) -> None:
        res = self.repo.record_error(_make_record(fingerprint="fp-fk"))
        self.assertEqual(self.repo.count_occurrences_for_group(res.group_id), 1)

        with self.assertRaises(sqlite3.IntegrityError):
            with transaction(self.conn):
                self.conn.execute(
                    """
                    INSERT INTO error_occurrences (
                        error_group_id, error_uid, timestamp, original_message, source, severity
                    ) VALUES (999999, 'uid-orphan', '2026-06-01T00:00:00.000000Z', 'x', 's', 'ERROR');
                    """
                )

        with transaction(self.conn):
            self.conn.execute("DELETE FROM error_groups WHERE id = ?;", (res.group_id,))
        self.assertEqual(self.repo.count_occurrences_for_group(res.group_id), 0)

    def test_database_stats_and_persistence_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "persist.db"
            conn1 = initialize_database(db_path)
            try:
                repo1 = ErrorRepository(conn1)
                self.assertEqual(repo1.get_database_stats().total_groups, 0)
                t1 = datetime(2026, 6, 1, 11, 0, 0, tzinfo=timezone.utc)
                t2 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
                repo1.record_error(_make_record(fingerprint="fp-p1", project="A", timestamp=t1))
                r2 = repo1.record_error(_make_record(fingerprint="fp-p2", project="B", timestamp=t2))
                repo1.record_error(_make_record(fingerprint="fp-p2", project="B", timestamp=t2))
                repo1.update_group_status(r2.group_id, "resolved")
            finally:
                conn1.close()

            conn2 = initialize_database(db_path)
            try:
                repo2 = ErrorRepository(conn2)
                stats = repo2.get_database_stats()
                self.assertEqual(stats.total_groups, 2)
                self.assertEqual(stats.open_groups, 1)
                self.assertEqual(stats.resolved_groups, 1)
                self.assertEqual(stats.ignored_groups, 0)
                self.assertEqual(stats.total_occurrences, 3)
                self.assertEqual(stats.distinct_projects, 2)
                self.assertEqual(stats.latest_occurrence_at, t2)
            finally:
                conn2.close()


if __name__ == "__main__":
    unittest.main()
