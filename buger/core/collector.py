"""Error collection pipeline: normalization, fingerprinting, queuing, and persistence."""

from __future__ import annotations

import logging
from pathlib import Path
import queue
import sqlite3
import threading
from typing import Callable

from buger.config.settings import BugerSettings
from buger.core.fingerprint import generate_fingerprint
from buger.core.models import ErrorRecord, RecordedErrorResult
from buger.core.normalizer import normalize_message
from buger.core.parser import ParsedError
from buger.database.connection import initialize_database
from buger.database.repository import ErrorRepository


def build_internal_logger(log_path: Path | None) -> logging.Logger:
    """Create an isolated logger for Buger's own internal diagnostics."""
    logger_name = f"buger.internal.{id(log_path) if log_path else 'null'}"
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.WARNING)
    logger.propagate = False

    if not logger.handlers:
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler: logging.Handler = logging.FileHandler(
                log_path, encoding="utf-8"
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            )
        else:
            handler = logging.NullHandler()
        logger.addHandler(handler)
    return logger


def build_error_record(event: ParsedError | ErrorRecord) -> ErrorRecord:
    """Convert a ParsedError into a fully normalized and fingerprinted ErrorRecord."""
    if isinstance(event, ErrorRecord):
        return event

    temp_record = ErrorRecord(
        error_type=event.error_type,
        original_message=event.original_message,
        normalized_message=normalize_message(event.original_message),
        fingerprint="pending",
        source=event.source,
        project=event.project,
        module=event.module,
        severity=event.severity,
        timestamp=event.timestamp,
        traceback=event.traceback,
        process_id=event.process_id,
        process_name=event.process_name,
        language=event.language,
        file_path=event.file_path,
        function_name=event.function_name,
        line_number=event.line_number,
    )
    fingerprint = generate_fingerprint(
        error_type=temp_record.error_type,
        normalized_message=temp_record.normalized_message or "",
        project=temp_record.project,
        module=temp_record.module,
        function_name=temp_record.function_name,
    )
    temp_record.fingerprint = fingerprint
    return temp_record


class ErrorCollector:
    """Normalizes, fingerprints, queues, and persists error records to SQLite."""

    def __init__(
        self,
        settings: BugerSettings | None = None,
        *,
        connection: sqlite3.Connection | None = None,
        connection_factory: Callable[[], sqlite3.Connection] | None = None,
        max_queue_size: int = 1000,
        internal_logger: logging.Logger | None = None,
    ) -> None:
        if max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")

        self._settings = settings or BugerSettings.load()
        self._external_conn = connection
        self._connection_factory = connection_factory
        self._queue: queue.Queue[ErrorRecord | None] = queue.Queue(
            maxsize=max_queue_size
        )
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._direct_write_lock = threading.Lock()

        log_path = (
            None
            if connection is not None and settings is None
            else self._settings.internal_log_path
        )
        self._owns_internal_logger = internal_logger is None
        self._internal_logger = internal_logger or build_internal_logger(log_path)

        self.collected_count = 0
        self.dropped_count = 0
        self.failed_count = 0

    @property
    def is_running(self) -> bool:
        """Return True when the background collector writer thread is active."""
        with self._lock:
            return (
                self._worker_thread is not None and self._worker_thread.is_alive()
            )

    def start(self) -> None:
        """Start the background writer thread for non-blocking queued ingestion."""
        with self._lock:
            if self._worker_thread is not None and self._worker_thread.is_alive():
                return
            if (
                self._external_conn is not None
                and self._connection_factory is None
            ):
                raise RuntimeError(
                    "Queued background worker requires a file-backed database or connection_factory."
                )
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="buger-collector-writer",
                daemon=True,
            )
            self._worker_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Flush queued errors and shut down the background writer thread cleanly."""
        with self._lock:
            thread = self._worker_thread
            if thread is None:
                self._close_internal_logger()
                return
            self._stop_event.set()

        deadline = threading.Event()
        remaining = max(timeout, 0.1)
        while thread.is_alive() and remaining > 0:
            try:
                self._queue.put(None, timeout=min(0.05, remaining))
                break
            except queue.Full:
                remaining -= 0.05
                deadline.wait(0.01)

        thread.join(timeout=timeout)
        with self._lock:
            if not thread.is_alive():
                self._worker_thread = None
            self._close_internal_logger()

    def close(self) -> None:
        """Stop worker thread if running and close any owned log handlers."""
        self.stop()
        with self._lock:
            self._close_internal_logger()

    def __enter__(self) -> ErrorCollector:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()

    def enqueue(self, event: ParsedError | ErrorRecord) -> bool:
        """Queue an error for asynchronous persistence without blocking the caller."""
        if not self.is_running:
            raise RuntimeError("ErrorCollector background worker is not running")

        try:
            record = build_error_record(event)
            self._queue.put_nowait(record)
            return True
        except queue.Full:
            with self._lock:
                self.dropped_count += 1
                dropped = self.dropped_count
            if dropped == 1 or dropped % 100 == 0:
                self._internal_logger.error(
                    "Buger ingestion queue full; dropped %d error(s).", dropped
                )
            return False
        except Exception as exc:
            self._record_internal_failure("Failed to enqueue error event", exc)
            return False

    def collect(self, event: ParsedError | ErrorRecord) -> RecordedErrorResult | None:
        """Synchronously normalize, fingerprint, and persist an error into SQLite."""
        try:
            record = build_error_record(event)
        except Exception as exc:
            self._record_internal_failure("Failed to build ErrorRecord", exc)
            return None

        with self._direct_write_lock:
            owned_conn: sqlite3.Connection | None = None
            try:
                if self._external_conn is not None:
                    conn = self._external_conn
                else:
                    owned_conn = self._open_connection()
                    conn = owned_conn
                repo = ErrorRepository(conn)
                result = repo.record_error(record)
                with self._lock:
                    self.collected_count += 1
                return result
            except Exception as exc:
                self._record_internal_failure(
                    "Failed to persist error record to SQLite", exc
                )
                return None
            finally:
                if owned_conn is not None:
                    try:
                        owned_conn.close()
                    except Exception:
                        pass

    def submit(
        self,
        event: ParsedError | ErrorRecord,
        *,
        prefer_async: bool = True,
    ) -> bool:
        """Submit an error via the async queue if running, otherwise synchronously."""
        if prefer_async and self.is_running:
            return self.enqueue(event)
        return self.collect(event) is not None

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until all currently queued items have been processed."""
        if not self.is_running:
            return True
        done = threading.Event()

        def _wait() -> None:
            self._queue.join()
            done.set()

        waiter = threading.Thread(target=_wait, daemon=True)
        waiter.start()
        return done.wait(timeout=timeout)

    def _open_connection(self) -> sqlite3.Connection:
        if self._connection_factory is not None:
            return self._connection_factory()
        self._settings.ensure_data_dir()
        return initialize_database(
            self._settings.db_path,
            busy_timeout_ms=self._settings.busy_timeout_ms,
        )

    def _close_internal_logger(self) -> None:
        if not self._owns_internal_logger:
            return
        for handler in list(self._internal_logger.handlers):
            try:
                handler.flush()
                handler.close()
            except Exception:
                pass
            self._internal_logger.removeHandler(handler)

    def report_internal_error(self, context: str, exc: Exception) -> None:
        """Record an internal Buger failure to the isolated diagnostic log."""
        self._record_internal_failure(context, exc)

    def _worker_loop(self) -> None:
        worker_conn: sqlite3.Connection | None = None
        try:
            worker_conn = self._open_connection()
            repo = ErrorRepository(worker_conn)
            while True:
                item = self._queue.get()
                try:
                    if item is None:
                        break
                    repo.record_error(item)
                    with self._lock:
                        self.collected_count += 1
                except Exception as exc:
                    self._record_internal_failure(
                        "Collector worker failed to persist queued error", exc
                    )
                finally:
                    self._queue.task_done()
        except Exception as exc:
            self._record_internal_failure(
                "Collector worker failed during initialization", exc
            )
        finally:
            if worker_conn is not None:
                try:
                    worker_conn.close()
                except Exception:
                    pass

    def _record_internal_failure(self, context: str, exc: Exception) -> None:
        with self._lock:
            self.failed_count += 1
        self._internal_logger.error("%s: %s", context, exc, exc_info=True)
