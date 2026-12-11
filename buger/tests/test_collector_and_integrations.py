"""Unit tests for ErrorCollector, BugerLoggingHandler, and exception hooks."""

from __future__ import annotations

import logging
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

from buger.config.settings import BugerSettings
from buger.core.collector import ErrorCollector
from buger.core.parser import ParsedError
from buger.database.connection import initialize_database
from buger.database.repository import ErrorRepository
from buger.integrations.python_exceptions import install_exception_hook
from buger.integrations.python_logging import (
    BugerLoggingHandler,
    install_logging_handler,
)


class TestErrorCollector(unittest.TestCase):
    def test_sync_collect_groups_volatile_messages_and_saves_occurrences(self) -> None:
        conn = initialize_database(":memory:")
        try:
            collector = ErrorCollector(connection=conn)
            r1 = collector.collect(
                ParsedError(
                    error_type="ValueError",
                    original_message="invalid item id 101",
                    source="python_logging",
                    project="Shop",
                    file_path="/app/cart.py",
                    function_name="add_item",
                    line_number=25,
                )
            )
            r2 = collector.collect(
                ParsedError(
                    error_type="ValueError",
                    original_message="invalid item id 202",
                    source="python_logging",
                    project="Shop",
                    file_path="/app/cart.py",
                    function_name="add_item",
                    line_number=29,
                )
            )
            self.assertIsNotNone(r1)
            self.assertIsNotNone(r2)
            assert r1 is not None and r2 is not None
            self.assertTrue(r1.is_new_group)
            self.assertFalse(r2.is_new_group)
            self.assertEqual(r1.group_id, r2.group_id)

            repo = ErrorRepository(conn)
            group = repo.get_group_by_id(r1.group_id)
            assert group is not None
            self.assertEqual(group.occurrence_count, 2)
            self.assertEqual(group.normalized_message, "invalid item id <num>")
            self.assertEqual(group.module, "cart.py")
            occurrences = repo.list_occurrences_for_group(group.id)
            self.assertEqual(len(occurrences), 2)
            self.assertEqual(
                {occ.original_message for occ in occurrences},
                {"invalid item id 101", "invalid item id 202"},
            )
        finally:
            conn.close()

    def test_queued_collector_persists_to_sqlite_and_stops_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            with ErrorCollector(settings, max_queue_size=50) as collector:
                for i in range(5):
                    accepted = collector.enqueue(
                        ParsedError(
                            error_type="TimeoutError",
                            original_message=f"timed out after {i + 1}s",
                            source="python_logging",
                            project="API",
                            file_path="/srv/client.py",
                            function_name="fetch",
                            line_number=10,
                        )
                    )
                    self.assertTrue(accepted)
                self.assertTrue(collector.flush(timeout=3.0))

            self.assertEqual(collector.collected_count, 5)
            conn = initialize_database(settings.db_path)
            try:
                repo = ErrorRepository(conn)
                groups = repo.list_error_groups()
                self.assertEqual(len(groups), 1)
                self.assertEqual(groups[0].occurrence_count, 5)
            finally:
                conn.close()

    def test_internal_failure_is_isolated_and_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            closed_conn = initialize_database(settings.db_path)
            closed_conn.close()

            collector = ErrorCollector(settings, connection=closed_conn)
            result = collector.collect(
                ParsedError(
                    error_type="RuntimeError",
                    original_message="cannot write",
                    source="test",
                )
            )
            self.assertIsNone(result)
            self.assertEqual(collector.failed_count, 1)
            collector.close()
            self.assertTrue(settings.internal_log_path.exists())
            log_text = settings.internal_log_path.read_text(encoding="utf-8")
            self.assertIn("Failed to persist error record", log_text)

    def test_bounded_queue_drops_cleanly_when_saturated(self) -> None:
        gate = threading.Event()

        def slow_connection() -> sqlite3.Connection:
            gate.wait(timeout=2.0)
            return initialize_database(":memory:")

        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            collector = ErrorCollector(
                settings,
                connection_factory=slow_connection,
                max_queue_size=2,
            )
            collector.start()
            try:
                results = [
                    collector.enqueue(
                        ParsedError(
                            error_type="BufferError",
                            original_message=f"burst {i}",
                            source="test",
                        )
                    )
                    for i in range(6)
                ]
                self.assertFalse(all(results))
                self.assertGreater(collector.dropped_count, 0)
            finally:
                gate.set()
                collector.close()


class TestPythonLoggingIntegration(unittest.TestCase):
    def test_logging_handler_captures_error_critical_and_exception_traceback(self) -> None:
        conn = initialize_database(":memory:")
        logger = logging.getLogger(f"test.buger.app.{id(self)}")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        try:
            collector = ErrorCollector(connection=conn)
            handler = install_logging_handler(
                collector,
                logger=logger,
                project="Billing",
                level=logging.ERROR,
                async_mode=False,
            )
            try:
                logger.debug("debug ignored")
                logger.info("info ignored")
                logger.warning("warning ignored at ERROR threshold")
                logger.error("plain error event")
                logger.critical("critical outage")
                try:
                    int("not-an-int")
                except ValueError:
                    logger.exception("Failed parsing invoice %s", 404)
            finally:
                logger.removeHandler(handler)

            repo = ErrorRepository(conn)
            groups = repo.list_error_groups()
            self.assertEqual(len(groups), 3)
            stats = repo.get_database_stats()
            self.assertEqual(stats.total_occurrences, 3)

            recent = repo.list_recent_occurrences(limit=10)
            value_err = next(o for o in recent if o.traceback is not None)
            self.assertIn("ValueError: invalid literal for int()", value_err.traceback or "")
            self.assertIn("Failed parsing invoice 404", value_err.original_message)
            self.assertEqual(value_err.source, "python_logging")
            self.assertEqual(value_err.severity, "ERROR")
        finally:
            conn.close()

    def test_logging_handler_supports_warning_when_configured_and_avoids_internal_loop(self) -> None:
        conn = initialize_database(":memory:")
        logger = logging.getLogger(f"test.buger.warn.{id(self)}")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        try:
            collector = ErrorCollector(connection=conn)
            handler = BugerLoggingHandler(
                collector,
                project="WarnTest",
                level=logging.WARNING,
                async_mode=False,
            )
            logger.addHandler(handler)
            try:
                logger.warning("cache miss spike")
                # Simulate an internal Buger log record accidentally routed to handler
                internal_record = logging.LogRecord(
                    name="buger.internal.self",
                    level=logging.ERROR,
                    pathname=__file__,
                    lineno=1,
                    msg="internal buger error",
                    args=(),
                    exc_info=None,
                )
                handler.emit(internal_record)
            finally:
                logger.removeHandler(handler)

            repo = ErrorRepository(conn)
            self.assertEqual(repo.get_database_stats().total_occurrences, 1)
        finally:
            conn.close()


class TestPythonExceptionHookIntegration(unittest.TestCase):
    def test_sys_and_threading_excepthooks_capture_and_chain_cleanly(self) -> None:
        original_sys_hook = sys.excepthook
        original_thread_hook = threading.excepthook
        chained_calls: list[str] = []

        def fake_prev_sys(exc_type, exc_val, exc_tb) -> None:
            chained_calls.append(f"sys:{exc_type.__name__}")

        def fake_prev_thread(args: threading.ExceptHookArgs) -> None:
            chained_calls.append(f"thread:{args.exc_type.__name__}")

        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            sys.excepthook = fake_prev_sys
            threading.excepthook = fake_prev_thread
            collector = ErrorCollector(settings)
            try:
                handle = install_exception_hook(
                    collector,
                    project="CrashApp",
                    severity="CRITICAL",
                )
                try:
                    try:
                        raise KeyError("missing_api_token")
                    except KeyError:
                        et, ev, tb = sys.exc_info()
                        assert et is not None and ev is not None
                        sys.excepthook(et, ev, tb)

                    # KeyboardInterrupt is ignored by Buger by default, still chained
                    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)

                    # Thread uncaught exception
                    def boom() -> None:
                        raise RuntimeError("background thread crashed")

                    worker = threading.Thread(target=boom)
                    worker.start()
                    worker.join(timeout=2.0)
                    time.sleep(0.02)
                finally:
                    handle.uninstall()

                self.assertIs(sys.excepthook, fake_prev_sys)
                self.assertIs(threading.excepthook, fake_prev_thread)
                self.assertIn("sys:KeyError", chained_calls)
                self.assertIn("sys:KeyboardInterrupt", chained_calls)
                self.assertIn("thread:RuntimeError", chained_calls)

                conn = initialize_database(settings.db_path)
                try:
                    repo = ErrorRepository(conn)
                    groups = repo.list_error_groups()
                    self.assertEqual(len(groups), 2)
                    error_types = {g.error_type for g in groups}
                    self.assertEqual(error_types, {"KeyError", "RuntimeError"})
                    recent = repo.list_recent_occurrences(limit=10)
                    self.assertTrue(all(o.source == "python_excepthook" for o in recent))
                    self.assertTrue(all(o.severity == "CRITICAL" for o in recent))
                finally:
                    conn.close()
            finally:
                collector.close()
                sys.excepthook = original_sys_hook
                threading.excepthook = original_thread_hook


if __name__ == "__main__":
    unittest.main()
