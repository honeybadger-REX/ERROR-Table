"""Tests for background service locking, PID lifecycle, recovery, and daemon start/stop."""

from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest

from buger.config.settings import BugerSettings
from buger.database.connection import initialize_database
from buger.database.repository import ErrorRepository
from buger.service.daemon import (
    start_background_collector,
    stop_background_collector,
)
from buger.service.lifecycle import (
    ProcessLock,
    get_service_status,
    get_stop_flag_path,
    is_process_alive,
    write_pid_file,
)


class TestLifecyclePrimitives(unittest.TestCase):
    def test_process_lock_prevents_duplicate_acquisition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "buger.lock"
            lock1 = ProcessLock(lock_path)
            lock2 = ProcessLock(lock_path)
            self.assertTrue(lock1.acquire())
            try:
                self.assertFalse(lock2.acquire())
            finally:
                lock1.release()
            self.assertTrue(lock2.acquire())
            lock2.release()

    def test_stale_pid_and_stop_flag_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            settings.ensure_data_dir()
            write_pid_file(settings.pid_path, pid=999999)
            get_stop_flag_path(settings).write_text("stop\n", encoding="utf-8")

            status = get_service_status(settings, clean_stale=True)
            self.assertFalse(status.running)
            self.assertTrue(status.stale_recovered)
            self.assertFalse(settings.pid_path.exists())
            self.assertFalse(get_stop_flag_path(settings).exists())


class TestBackgroundDaemon(unittest.TestCase):
    def test_start_prevent_duplicate_collect_logs_stop_and_recover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            log_file = Path(tmp) / "service.log"
            log_file.write_text("2026-06-01 09:00:00 INFO ready\n", encoding="utf-8")

            # Pre-register a log file source before starting daemon
            init_conn = initialize_database(settings.db_path)
            try:
                ErrorRepository(init_conn).register_log_source(
                    log_file, project="DaemonProj"
                )
            finally:
                init_conn.close()

            start_res = start_background_collector(
                settings, timeout=8.0, poll_interval_seconds=0.1
            )
            try:
                self.assertTrue(start_res.started)
                self.assertFalse(start_res.already_running)
                self.assertIsNotNone(start_res.pid)
                assert start_res.pid is not None
                self.assertTrue(is_process_alive(start_res.pid))

                # Second startup must NOT spawn a duplicate instance
                dup_res = start_background_collector(settings, timeout=5.0)
                self.assertFalse(dup_res.started)
                self.assertTrue(dup_res.already_running)
                self.assertEqual(dup_res.pid, start_res.pid)

                # Append a traceback to the monitored log file while daemon is running
                with open(log_file, "a", encoding="utf-8") as fh:
                    fh.write("Traceback (most recent call last):\n")
                    fh.write('  File "server.py", line 88, in serve\n')
                    fh.write("    handle_req()\n")
                    fh.write("ConnectionResetError: peer reset 104\n")

                deadline = time.monotonic() + 6.0
                collected = []
                while time.monotonic() < deadline:
                    check_conn = initialize_database(settings.db_path)
                    try:
                        collected = ErrorRepository(check_conn).list_error_groups()
                    finally:
                        check_conn.close()
                    if collected:
                        break
                    time.sleep(0.1)

                self.assertEqual(len(collected), 1)
                self.assertEqual(collected[0].error_type, "ConnectionResetError")
                self.assertEqual(collected[0].project, "DaemonProj")

                stop_res = stop_background_collector(settings, timeout=6.0)
                self.assertTrue(stop_res.stopped)
                self.assertTrue(stop_res.was_running)
                self.assertFalse(is_process_alive(start_res.pid))
                self.assertFalse(settings.pid_path.exists())
            finally:
                # Guarantee cleanup even if an assertion failed mid-test
                stop_background_collector(settings, timeout=3.0)

            # Simulate unexpected crash leftovers and verify clean recovery on restart
            write_pid_file(settings.pid_path, pid=999999)
            get_stop_flag_path(settings).write_text("stop\n", encoding="utf-8")
            restart_res = start_background_collector(
                settings, timeout=8.0, poll_interval_seconds=0.1
            )
            try:
                self.assertTrue(restart_res.started)
                self.assertTrue(restart_res.stale_recovered)
            finally:
                stop_res_2 = stop_background_collector(settings, timeout=6.0)
                self.assertTrue(stop_res_2.stopped)


if __name__ == "__main__":
    unittest.main()
