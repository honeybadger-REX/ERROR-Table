"""Unit tests for message normalization, fingerprinting, and error parsing."""

from __future__ import annotations

import sys
import unittest

from buger.core.fingerprint import generate_fingerprint
from buger.core.normalizer import normalize_message
from buger.core.parser import (
    TracebackStreamParser,
    parse_exception,
    parse_log_line,
    parse_traceback_text,
)


class TestNormalizerAndFingerprint(unittest.TestCase):
    def test_normalize_message_replaces_volatile_tokens(self) -> None:
        raw = (
            "2026-06-01T12:34:56.789Z request 550e8400-e29b-41d4-a716-446655440000 "
            "from 192.168.1.10:8080 failed at object 0x7ff9a2c with code 503"
        )
        normalized = normalize_message(raw)
        self.assertEqual(
            normalized,
            "<timestamp> request <uuid> from <ip> failed at object <hex> with code <num>",
        )

    def test_fingerprint_groups_equivalent_errors_and_separates_projects(self) -> None:
        msg1 = normalize_message("Order 101 failed for user 55")
        msg2 = normalize_message("Order 999 failed for user 12")
        self.assertEqual(msg1, msg2)

        fp1 = generate_fingerprint(
            error_type="ValueError",
            normalized_message=msg1,
            project="Project-A",
            module="orders.py",
            function_name="checkout",
        )
        fp2 = generate_fingerprint(
            error_type="ValueError",
            normalized_message=msg2,
            project="Project-A",
            module="orders.py",
            function_name="checkout",
        )
        fp_other_project = generate_fingerprint(
            error_type="ValueError",
            normalized_message=msg1,
            project="Project-B",
            module="orders.py",
            function_name="checkout",
        )
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp_other_project)


class TestParser(unittest.TestCase):
    def test_parse_live_exception_preserves_traceback_and_innermost_frame(self) -> None:
        def inner() -> None:
            raise ZeroDivisionError("cannot divide by 0")

        def outer() -> None:
            inner()

        try:
            outer()
        except ZeroDivisionError:
            exc_type, exc_val, exc_tb = sys.exc_info()
            assert exc_type is not None and exc_val is not None
            parsed = parse_exception(
                exc_type,
                exc_val,
                exc_tb,
                project="math-svc",
                source="python_excepthook",
            )

        self.assertEqual(parsed.error_type, "ZeroDivisionError")
        self.assertEqual(parsed.original_message, "cannot divide by 0")
        self.assertEqual(parsed.function_name, "inner")
        self.assertIsNotNone(parsed.line_number)
        self.assertIn("Traceback (most recent call last):", parsed.traceback or "")
        self.assertIn("ZeroDivisionError: cannot divide by 0", parsed.traceback or "")

    def test_parse_traceback_text_handles_python_311_carets(self) -> None:
        tb_text = "\n".join(
            [
                "Traceback (most recent call last):",
                '  File "/app/auth.py", line 42, in verify_token',
                "    return payload['sub']",
                "           ~~~~~~~^^^^^^^",
                "KeyError: 'sub'",
            ]
        )
        parsed = parse_traceback_text(tb_text, project="auth")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.error_type, "KeyError")
        self.assertEqual(parsed.original_message, "'sub'")
        self.assertEqual(parsed.file_path, "/app/auth.py")
        self.assertEqual(parsed.function_name, "verify_token")
        self.assertEqual(parsed.line_number, 42)
        self.assertEqual(parsed.traceback, tb_text)

    def test_parse_log_line_filters_non_errors(self) -> None:
        self.assertIsNone(parse_log_line("2026-06-01 09:00:00 INFO Server started"))
        self.assertIsNone(parse_log_line("Processing 0 errors in batch"))
        self.assertIsNone(parse_log_line("2026-06-01 09:00:00 WARNING Low disk space"))

        warn = parse_log_line(
            "2026-06-01 09:00:00 WARNING Low disk space",
            allowed_levels=("WARNING", "ERROR", "CRITICAL"),
        )
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertEqual(warn.severity, "WARNING")

        err = parse_log_line(
            "2026-06-01 09:00:01,500 ERROR ConnectionError: DB refused port 5432"
        )
        self.assertIsNotNone(err)
        assert err is not None
        self.assertEqual(err.severity, "ERROR")
        self.assertEqual(err.error_type, "ConnectionError")
        self.assertEqual(err.original_message, "DB refused port 5432")

        crit = parse_log_line("[CRITICAL] Out of memory")
        self.assertIsNotNone(crit)
        assert crit is not None
        self.assertEqual(crit.severity, "CRITICAL")
        self.assertEqual(crit.error_type, "LogCritical")
        self.assertEqual(crit.original_message, "Out of memory")

    def test_stream_parser_groups_multiline_traceback(self) -> None:
        parser = TracebackStreamParser(project="worker", source="subprocess")
        lines = [
            "2026-06-01 09:00:00 INFO Worker booting\n",
            "Traceback (most recent call last):\n",
            '  File "worker.py", line 18, in handle\n',
            "    run_step()\n",
            "RuntimeError: step 7 timed out\n",
            "2026-06-01 09:00:02 CRITICAL Fatal worker exit\n",
        ]
        emitted = []
        for line in lines:
            emitted.extend(parser.feed_line(line))
        flushed = parser.flush()
        if flushed is not None:
            emitted.append(flushed)

        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[0].error_type, "RuntimeError")
        self.assertEqual(emitted[0].function_name, "handle")
        self.assertIn("Traceback (most recent call last):", emitted[0].traceback or "")
        self.assertEqual(emitted[1].severity, "CRITICAL")
        self.assertEqual(emitted[1].original_message, "Fatal worker exit")


if __name__ == "__main__":
    unittest.main()
