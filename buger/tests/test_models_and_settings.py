"""Unit tests for Buger data models and per-user settings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buger.config.settings import BugerSettings
from buger.core.models import (
    ErrorRecord,
    format_utc_iso,
    normalize_utc_datetime,
    parse_utc_iso,
)


class TestTimestampHelpers(unittest.TestCase):
    def test_naive_datetime_treated_as_utc(self) -> None:
        naive = datetime(2026, 5, 1, 10, 30, 0)
        normalized = normalize_utc_datetime(naive)
        self.assertEqual(normalized.tzinfo, timezone.utc)
        self.assertEqual(format_utc_iso(naive), "2026-05-01T10:30:00.000000Z")

    def test_offset_datetime_converted_to_utc(self) -> None:
        plus_five_thirty = timezone(timedelta(hours=5, minutes=30))
        aware = datetime(2026, 5, 1, 15, 30, 0, tzinfo=plus_five_thirty)
        self.assertEqual(format_utc_iso(aware), "2026-05-01T10:00:00.000000Z")
        parsed = parse_utc_iso("2026-05-01T10:00:00.000000Z")
        self.assertEqual(parsed, aware.astimezone(timezone.utc))


class TestErrorRecord(unittest.TestCase):
    def test_defaults_and_module_extraction(self) -> None:
        record = ErrorRecord(
            error_type="ValueError",
            original_message="bad input",
            fingerprint="fp-123",
            source="python_logging",
            file_path=r"C:\workspace\app\auth.py",
            project="  ",
        )
        self.assertEqual(record.project, "default")
        self.assertEqual(record.module, "auth.py")
        self.assertEqual(record.normalized_message, "bad input")
        self.assertEqual(record.severity, "ERROR")
        self.assertEqual(record.timestamp.tzinfo, timezone.utc)
        self.assertTrue(len(record.error_uid) > 0)

    def test_posix_module_extraction(self) -> None:
        record = ErrorRecord(
            error_type="RuntimeError",
            original_message="boom",
            fingerprint="fp-456",
            source="subprocess",
            file_path="/opt/service/database.py",
        )
        self.assertEqual(record.module, "database.py")

    def test_validation_rejects_invalid_fields(self) -> None:
        with self.assertRaises(ValueError):
            ErrorRecord(
                error_type="",
                original_message="msg",
                fingerprint="fp",
                source="src",
            )
        with self.assertRaises(ValueError):
            ErrorRecord(
                error_type="TypeError",
                original_message="msg",
                fingerprint="fp",
                source="src",
                severity="DEBUG",
            )
        with self.assertRaises(ValueError):
            ErrorRecord(
                error_type="TypeError",
                original_message="msg",
                fingerprint="fp",
                source="src",
                line_number=-1,
            )


class TestSettings(unittest.TestCase):
    def test_env_override_independent_of_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "custom-data"
            with patch.dict(
                os.environ,
                {"BUGER_DATA_DIR": str(data_dir)},
                clear=False,
            ):
                os.environ.pop("BUGER_DB_PATH", None)
                settings_a = BugerSettings.load()
                with tempfile.TemporaryDirectory() as other_cwd:
                    old_cwd = os.getcwd()
                    try:
                        os.chdir(other_cwd)
                        settings_b = BugerSettings.load()
                    finally:
                        os.chdir(old_cwd)

            self.assertEqual(settings_a.data_dir, data_dir.resolve())
            self.assertEqual(settings_a.db_path, data_dir.resolve() / "buger.db")
            self.assertEqual(settings_a.db_path, settings_b.db_path)


if __name__ == "__main__":
    unittest.main()
