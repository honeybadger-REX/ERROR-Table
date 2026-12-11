"""Tests for streaming subprocess monitoring and log-file monitoring."""

from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from buger.config.settings import BugerSettings
from buger.core.collector import ErrorCollector
from buger.database.connection import initialize_database
from buger.database.repository import ErrorRepository
from buger.integrations.file_monitor import LogFileMonitor
from buger.integrations.subprocess_monitor import (
    SubprocessMonitor,
    run_monitored_process,
)


class TestSubprocessMonitor(unittest.TestCase):
    def test_streams_errors_while_long_running_process_is_still_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            signal_file = Path(tmp) / "done.flag"
            script = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "print('INFO: booting worker', flush=True)\n"
                "print('ERROR: live failure 101', file=sys.stderr, flush=True)\n"
                "print('Traceback (most recent call last):', file=sys.stderr, flush=True)\n"
                "print('  File \"worker.py\", line 9, in step', file=sys.stderr, flush=True)\n"
                "print('RuntimeError: connection dropped 55', file=sys.stderr, flush=True)\n"
                f"flag = Path({str(signal_file)!r})\n"
                "deadline = time.monotonic() + 10.0\n"
                "while not flag.exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.05)\n"
            )
            with ErrorCollector(settings) as collector:
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                monitor = SubprocessMonitor(
                    [sys.executable, "-u", "-c", script],
                    collector=collector,
                    project="LongWorker",
                    passthrough=True,
                    stdout_stream=out_buf,
                    stderr_stream=err_buf,
                )
                pid = monitor.start()
                self.assertGreater(pid, 0)

                # Poll DB while child is STILL running (must not wait for exit)
                conn = initialize_database(settings.db_path)
                try:
                    repo = ErrorRepository(conn)
                    deadline = time.monotonic() + 5.0
                    groups = []
                    while time.monotonic() < deadline:
                        groups = repo.list_error_groups()
                        if len(groups) >= 2:
                            break
                        time.sleep(0.05)

                    self.assertIsNone(
                        monitor.poll(),
                        "Expected subprocess to still be running when errors were collected",
                    )
                    self.assertEqual(len(groups), 2)
                    self.assertEqual(
                        {g.error_type for g in groups},
                        {"LogError", "RuntimeError"},
                    )
                finally:
                    conn.close()
                    signal_file.write_text("stop", encoding="utf-8")

                rc = monitor.wait(timeout=5.0)
                self.assertEqual(rc, 0)
                self.assertIn("INFO: booting worker", out_buf.getvalue())
                self.assertIn("RuntimeError: connection dropped 55", err_buf.getvalue())

    def test_preserves_exit_code_and_records_silent_nonzero_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            with ErrorCollector(settings) as collector:
                rc_ok = run_monitored_process(
                    [sys.executable, "-c", "print('healthy')"],
                    collector=collector,
                    project="CLIApp",
                    passthrough=False,
                )
                rc_fail = run_monitored_process(
                    [sys.executable, "-c", "import sys; sys.exit(42)"],
                    collector=collector,
                    project="CLIApp",
                    passthrough=False,
                )
                collector.flush(timeout=3.0)

            self.assertEqual(rc_ok, 0)
            self.assertEqual(rc_fail, 42)
            conn = initialize_database(settings.db_path)
            try:
                repo = ErrorRepository(conn)
                groups = repo.list_error_groups()
                self.assertEqual(len(groups), 1)
                self.assertEqual(groups[0].error_type, "SubprocessExitError")
                self.assertIn("<num>", groups[0].normalized_message)
                occs = repo.list_occurrences_for_group(groups[0].id)
                self.assertEqual(len(occs), 1)
                self.assertIn("exited with code 42", occs[0].original_message)
            finally:
                conn.close()


class TestLogFileMonitor(unittest.TestCase):
    def test_tails_multiline_tracebacks_persists_offset_and_handles_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            log_file = Path(tmp) / "app.log"
            log_file.write_text("2026-06-01 10:00:00 INFO startup\n", encoding="utf-8")

            conn = initialize_database(settings.db_path)
            collector = ErrorCollector(settings, connection=conn)
            try:
                repo = ErrorRepository(conn)
                repo.register_log_source(log_file, project="WebAPI")

                monitor = LogFileMonitor(collector=collector, repository=repo)
                self.assertEqual(monitor.poll_once(), 0)

                # Write partial line without newline: should wait until newline completes
                with open(log_file, "a", encoding="utf-8") as fh:
                    fh.write("2026-06-01 10:00:01 ERROR partial")
                self.assertEqual(monitor.poll_once(), 0)

                with open(log_file, "a", encoding="utf-8") as fh:
                    fh.write(" failure 10\n")
                    fh.write("Traceback (most recent call last):\n")
                    fh.write('  File "views.py", line 14, in index\n')
                    fh.write("    return 1 / 0\n")
                    fh.write("ZeroDivisionError: division by zero\n")

                emitted = monitor.poll_once()
                self.assertEqual(emitted, 2)
                self.assertEqual(repo.get_database_stats().total_occurrences, 2)

                # Restarting monitor with new instance must not re-read already committed bytes
                monitor_restarted = LogFileMonitor(collector=collector, repository=repo)
                self.assertEqual(monitor_restarted.poll_once(), 0)
                self.assertEqual(repo.get_database_stats().total_occurrences, 2)

                # Truncate file in place (copytruncate rotation)
                log_file.write_text(
                    "2026-06-01 10:05:00 CRITICAL Disk full\n",
                    encoding="utf-8",
                )
                self.assertEqual(monitor_restarted.poll_once(), 1)
                self.assertEqual(repo.get_database_stats().total_occurrences, 3)
            finally:
                collector.close()
                conn.close()

    def test_handles_missing_log_file_and_rotation_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            log_file = Path(tmp) / "missing.log"

            conn = initialize_database(settings.db_path)
            collector = ErrorCollector(settings, connection=conn)
            try:
                repo = ErrorRepository(conn)
                repo.register_log_source(log_file, project="MissingTest")
                monitor = LogFileMonitor(collector=collector, repository=repo)

                # Missing file should not crash
                self.assertEqual(monitor.poll_once(), 0)
                self.assertEqual(monitor.poll_once(), 0)

                # File appears later
                log_file.write_text(
                    "2026-06-01 11:00:00 ERROR First error after creation\n",
                    encoding="utf-8",
                )
                self.assertEqual(monitor.poll_once(), 1)

                # Rotate by renaming and creating a brand-new file with more bytes
                rotated = Path(tmp) / "missing.log.1"
                os.replace(log_file, rotated)
                log_file.write_text(
                    "2026-06-01 11:01:00 ERROR New rotated file error message that is longer than previous\n",
                    encoding="utf-8",
                )
                self.assertEqual(monitor.poll_once(), 1)
                self.assertEqual(repo.get_database_stats().total_occurrences, 2)
            finally:
                collector.close()
                conn.close()


if __name__ == "__main__":
    unittest.main()
