"""Background monitoring engine coordinating configured error sources."""

from __future__ import annotations

import sqlite3
import threading
from typing import Callable

from buger.config.settings import BugerSettings
from buger.core.collector import ErrorCollector
from buger.database.connection import initialize_database
from buger.database.repository import ErrorRepository
from buger.integrations.file_monitor import LogFileMonitor


class MonitoringEngine:
    """Coordinates continuous polling of configured log sources."""

    def __init__(
        self,
        settings: BugerSettings,
        collector: ErrorCollector,
        *,
        poll_interval_seconds: float = 0.5,
        allowed_levels: tuple[str, ...] = ("ERROR", "CRITICAL"),
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")
        self._settings = settings
        self._collector = collector
        self._poll_interval = poll_interval_seconds
        self._allowed_levels = allowed_levels
        self._conn: sqlite3.Connection | None = None
        self._file_monitor: LogFileMonitor | None = None
        self._stop_event = threading.Event()

    def initialize(self) -> None:
        """Initialize database state and log-file monitor."""
        if self._conn is not None:
            return
        self._settings.ensure_data_dir()
        self._conn = initialize_database(
            self._settings.db_path,
            busy_timeout_ms=self._settings.busy_timeout_ms,
        )
        repo = ErrorRepository(self._conn)
        self._file_monitor = LogFileMonitor(
            collector=self._collector,
            repository=repo,
            allowed_levels=self._allowed_levels,
        )
        self._file_monitor.sync_sources()

    def poll_once(self) -> int:
        """Execute one monitoring cycle across all enabled sources."""
        if self._file_monitor is None:
            self.initialize()
        assert self._file_monitor is not None
        try:
            return self._file_monitor.poll_once()
        except Exception as exc:
            self._collector.report_internal_error("MonitoringEngine poll failed", exc)
            return 0

    def request_stop(self) -> None:
        """Signal the monitoring loop to stop."""
        self._stop_event.set()

    def run_until_stopped(
        self,
        *,
        external_stop_check: Callable[[], bool] | None = None,
    ) -> None:
        """Poll configured sources until stopped via request_stop() or external_stop_check."""
        self.initialize()
        while not self._stop_event.is_set():
            if external_stop_check is not None and external_stop_check():
                self._stop_event.set()
                break
            self.poll_once()
            self._stop_event.wait(self._poll_interval)
        self.shutdown()

    def shutdown(self) -> None:
        """Flush buffered events and close monitoring database resources."""
        if self._file_monitor is not None:
            try:
                self._file_monitor.flush_all()
            except Exception as exc:
                self._collector.report_internal_error(
                    "MonitoringEngine flush failed", exc
                )
            self._file_monitor = None

        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
