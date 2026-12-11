"""Unit and CLI tests for Buger commands (`buger`, `table`, `status`, `stop`, `watch`, `run`, `sources`)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from buger.cli.commands import cmd_table, cmd_watch
from buger.cli.main import main
from buger.config.settings import BugerSettings
from buger.core.collector import ErrorCollector
from buger.core.parser import ParsedError
from buger.database.connection import initialize_database
from buger.database.repository import ErrorRepository


class TestCliCommands(unittest.TestCase):
    def test_table_empty_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            out = io.StringIO()
            rc = cmd_table(settings, out=out)
            self.assertEqual(rc, 0)
            self.assertIn("No errors recorded yet.", out.getvalue())

    def test_table_displays_groups_ordered_with_pagination_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            conn = initialize_database(settings.db_path)
            collector = ErrorCollector(settings, connection=conn)
            try:
                t0 = datetime(2026, 6, 1, 9, 0, 0, tzinfo=timezone.utc)
                collector.collect(
                    ParsedError(
                        error_type="TypeError",
                        original_message="bad arg 1 for function with a very long diagnostic detail " * 2,
                        source="python_logging",
                        project="Alpha",
                        file_path="/app/auth.py",
                        function_name="login",
                        traceback="Traceback (most recent call last):\n  INTERNAL_TRACE_MARKER",
                        timestamp=t0,
                    )
                )
                collector.collect(
                    ParsedError(
                        error_type="TypeError",
                        original_message="bad arg 2 for function with a very long diagnostic detail " * 2,
                        source="python_logging",
                        project="Alpha",
                        file_path="/app/auth.py",
                        function_name="login",
                        traceback="Traceback (most recent call last):\n  INTERNAL_TRACE_MARKER",
                        timestamp=t0 + timedelta(minutes=1),
                    )
                )
                collector.collect(
                    ParsedError(
                        error_type="ValueError",
                        original_message="invalid port 9999",
                        source="subprocess",
                        project="Beta",
                        severity="CRITICAL",
                        file_path="/app/main.py",
                        function_name="boot",
                        timestamp=t0 + timedelta(minutes=5),
                    )
                )
            finally:
                collector.close()
                conn.close()

            out = io.StringIO()
            rc = cmd_table(settings, limit=1, page=1, out=out)
            self.assertEqual(rc, 0)
            rendered = out.getvalue()
            for header in (
                "ID",
                "TYPE",
                "MESSAGE",
                "PROJECT",
                "MODULE",
                "FIRST SEEN (UTC)",
                "LAST SEEN (UTC)",
                "COUNT",
                "STATUS",
            ):
                self.assertIn(header, rendered)
            self.assertIn("ValueError", rendered)
            self.assertIn("Beta", rendered)
            self.assertNotIn("TypeError", rendered)
            self.assertIn("page 1/2", rendered)

            out_page2 = io.StringIO()
            rc2 = cmd_table(settings, limit=1, page=2, out=out_page2)
            self.assertEqual(rc2, 0)
            page2_text = out_page2.getvalue()
            self.assertIn("TypeError", page2_text)
            self.assertIn("auth.py", page2_text)
            self.assertIn("...", page2_text)
            self.assertNotIn("INTERNAL_TRACE_MARKER", page2_text)

            out_filtered = io.StringIO()
            rc3 = cmd_table(settings, project="Alpha", out=out_filtered)
            self.assertEqual(rc3, 0)
            self.assertIn("TypeError", out_filtered.getvalue())
            self.assertNotIn("ValueError", out_filtered.getvalue())

    def test_watch_streams_tail_and_new_occurrences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = BugerSettings.load(data_dir=tmp)
            conn = initialize_database(settings.db_path)
            collector = ErrorCollector(settings, connection=conn)
            try:
                collector.collect(
                    ParsedError(
                        error_type="KeyError",
                        original_message="initial missing key",
                        source="python_logging",
                        project="WatchProj",
                        file_path="/srv/cache.py",
                        line_number=11,
                    )
                )
            finally:
                collector.close()
                conn.close()

            stop_event = threading.Event()
            out = io.StringIO()

            def _inject_later() -> None:
                c = ErrorCollector(settings)
                try:
                    c.collect(
                        ParsedError(
                            error_type="RuntimeError",
                            original_message="live watched error",
                            source="subprocess",
                            project="WatchProj",
                            severity="CRITICAL",
                            file_path="/srv/worker.py",
                            line_number=44,
                        )
                    )
                finally:
                    c.close()

            # Inject a new occurrence asynchronously after watch prints initial tail
            timer = threading.Timer(0.15, _inject_later)
            timer.start()
            try:
                rc = cmd_watch(
                    settings,
                    interval=0.2,
                    tail=1,
                    out=out,
                    stop_event=stop_event,
                    max_iterations=3,
                )
            finally:
                timer.join(timeout=2.0)

            self.assertEqual(rc, 0)
            output = out.getvalue()
            self.assertIn("initial missing key", output)
            self.assertIn("live watched error", output)

    def test_cli_main_run_preserves_exit_code_and_passes_child_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            child_script = (
                "import sys\n"
                "assert '--child-flag' in sys.argv, sys.argv\n"
                "print('ERROR: bad request 12', file=sys.stderr, flush=True)\n"
                "sys.exit(17)\n"
            )
            with redirect_stderr(io.StringIO()):
                rc = main(
                    [
                        "--data-dir",
                        tmp,
                        "run",
                        "--project",
                        "RunnerProj",
                        "--",
                        sys.executable,
                        "-c",
                        child_script,
                        "--child-flag",
                    ]
                )
            self.assertEqual(rc, 17)

            settings = BugerSettings.load(data_dir=tmp)
            conn = initialize_database(settings.db_path)
            try:
                groups = ErrorRepository(conn).list_error_groups()
                self.assertEqual(len(groups), 1)
                self.assertEqual(groups[0].project, "RunnerProj")
                self.assertEqual(groups[0].error_type, "LogError")
            finally:
                conn.close()

    def test_cli_sources_and_status_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "app.log"
            log_file.write_text("line1\n", encoding="utf-8")

            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    main(["--data-dir", tmp, "sources", "add", str(log_file), "--project", "Svc"]),
                    0,
                )
                self.assertEqual(main(["--data-dir", tmp, "sources", "list"]), 0)
                self.assertEqual(main(["--data-dir", tmp, "status"]), 0)
                self.assertEqual(
                    main(["--data-dir", tmp, "sources", "remove", str(log_file)]),
                    0,
                )


if __name__ == "__main__":
    unittest.main()
