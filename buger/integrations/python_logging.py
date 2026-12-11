"""Python standard-library `logging.Handler` integration for Buger."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import threading
import traceback

from buger.core.collector import ErrorCollector
from buger.core.parser import ParsedError, extract_traceback_location


def _map_log_severity(levelno: int) -> str | None:
    if levelno >= logging.CRITICAL:
        return "CRITICAL"
    if levelno >= logging.ERROR:
        return "ERROR"
    if levelno >= logging.WARNING:
        return "WARNING"
    return None


class BugerLoggingHandler(logging.Handler):
    """Logging handler that forwards ERROR and CRITICAL (or WARNING+) logs to Buger."""

    def __init__(
        self,
        collector: ErrorCollector,
        *,
        project: str = "default",
        level: int = logging.ERROR,
        source: str = "python_logging",
        async_mode: bool = True,
    ) -> None:
        if level < logging.WARNING:
            raise ValueError(
                "BugerLoggingHandler minimum level must be WARNING or higher."
            )
        super().__init__(level=level)
        self._collector = collector
        self._project = project
        self._source = source
        self._async_mode = async_mode
        self._local = threading.local()

    def emit(self, record: logging.LogRecord) -> None:
        """Convert an eligible LogRecord into a ParsedError and submit it to Buger."""
        if record.name.startswith("buger.internal"):
            return
        if getattr(self._local, "in_emit", False):
            return

        severity = _map_log_severity(record.levelno)
        if severity is None:
            return

        self._local.in_emit = True
        try:
            parsed = self._record_to_parsed_error(record, severity)
            self._collector.submit(parsed, prefer_async=self._async_mode)
        except Exception:
            self.handleError(record)
        finally:
            self._local.in_emit = False

    def _record_to_parsed_error(
        self,
        record: logging.LogRecord,
        severity: str,
    ) -> ParsedError:
        timestamp = datetime.fromtimestamp(record.created, tz=timezone.utc)
        log_message = record.getMessage().strip()

        file_path: str | None = record.pathname or None
        function_name: str | None = record.funcName or None
        line_number: int | None = record.lineno if record.lineno and record.lineno > 0 else None
        tb_text: str | None = None
        error_type = f"Log{severity.title()}"
        original_message = log_message or error_type

        if record.exc_info and record.exc_info[0] is not None:
            exc_type, exc_value, exc_tb = record.exc_info
            error_type = exc_type.__name__
            exc_msg = str(exc_value).strip() if exc_value is not None else ""
            if log_message and exc_msg and exc_msg not in log_message:
                original_message = f"{log_message}: {exc_msg}"
            elif log_message:
                original_message = log_message
            elif exc_msg:
                original_message = exc_msg
            else:
                original_message = error_type

            tb_text = "".join(
                traceback.format_exception(exc_type, exc_value, exc_tb)
            ).rstrip() or None
            tb_file, tb_func, tb_line = extract_traceback_location(exc_tb)
            if tb_file is not None:
                file_path = tb_file
                function_name = tb_func
                line_number = tb_line
        elif record.stack_info:
            tb_text = str(record.stack_info).rstrip() or None

        return ParsedError(
            error_type=error_type,
            original_message=original_message,
            source=self._source,
            project=self._project,
            severity=severity,
            timestamp=timestamp,
            traceback=tb_text,
            process_id=record.process if record.process is not None else os.getpid(),
            process_name=record.processName,
            language="python",
            file_path=file_path,
            function_name=function_name,
            line_number=line_number,
        )


def install_logging_handler(
    collector: ErrorCollector,
    *,
    logger: logging.Logger | None = None,
    project: str = "default",
    level: int = logging.ERROR,
    async_mode: bool = True,
) -> BugerLoggingHandler:
    """Attach a BugerLoggingHandler to the target (or root) logger."""
    target_logger = logger if logger is not None else logging.getLogger()
    handler = BugerLoggingHandler(
        collector,
        project=project,
        level=level,
        async_mode=async_mode,
    )
    target_logger.addHandler(handler)
    return handler
