"""Continuous log-file monitor with rotation, truncation, and offset persistence."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path

from buger.core.collector import ErrorCollector
from buger.core.models import MonitoredSource
from buger.core.parser import TracebackStreamParser
from buger.database.repository import ErrorRepository


def compute_file_id(stat_result: os.stat_result) -> str:
    """Return a stable OS file identifier string for rotation detection."""
    return f"{stat_result.st_dev}:{stat_result.st_ino}"


@dataclass
class _WatchedFileState:
    source: MonitoredSource
    parser: TracebackStreamParser
    offset: int
    file_id: str | None
    missing_reported: bool = field(default=False)


class LogFileMonitor:
    """Polls configured log files for new error entries without blocking."""

    def __init__(
        self,
        *,
        collector: ErrorCollector,
        repository: ErrorRepository,
        allowed_levels: tuple[str, ...] = ("ERROR", "CRITICAL"),
        max_bytes_per_poll: int = 1024 * 1024,
    ) -> None:
        self._collector = collector
        self._repo = repository
        self._allowed_levels = tuple(lvl.upper() for lvl in allowed_levels)
        self._max_bytes_per_poll = max_bytes_per_poll
        self._states: dict[int, _WatchedFileState] = {}

    def sync_sources(self) -> None:
        """Synchronize active watched files with enabled log sources in SQLite."""
        enabled_sources = self._repo.list_enabled_log_sources()
        active_ids = {src.id for src in enabled_sources}

        for removed_id in list(self._states.keys()):
            if removed_id not in active_ids:
                state = self._states.pop(removed_id)
                flushed = state.parser.flush()
                if flushed is not None:
                    self._collector.submit(flushed)

        for src in enabled_sources:
            existing = self._states.get(src.id)
            if existing is None:
                self._states[src.id] = _WatchedFileState(
                    source=src,
                    parser=TracebackStreamParser(
                        project=src.project,
                        source="file_monitor",
                        allowed_levels=self._allowed_levels,
                    ),
                    offset=src.last_offset,
                    file_id=src.last_file_id,
                )
            else:
                existing.source = src

    def poll_once(self) -> int:
        """Poll all enabled log files once and return the number of emitted events."""
        self.sync_sources()
        total_emitted = 0
        for state in list(self._states.values()):
            total_emitted += self._poll_file(state)
        return total_emitted

    def flush_all(self) -> int:
        """Flush any buffered partial tracebacks across all watched files."""
        emitted = 0
        for state in self._states.values():
            flushed = state.parser.flush()
            if flushed is not None and self._collector.submit(flushed):
                emitted += 1
        return emitted

    def _poll_file(self, state: _WatchedFileState) -> int:
        path = Path(state.source.target)
        try:
            stat_res = path.stat()
        except FileNotFoundError:
            if not state.missing_reported:
                state.missing_reported = True
                self._collector.report_internal_error(
                    f"Monitored log file not found: {path}",
                    FileNotFoundError(str(path)),
                )
            return 0
        except OSError as exc:
            self._collector.report_internal_error(
                f"Failed to stat monitored log file {path}", exc
            )
            return 0

        state.missing_reported = False
        current_file_id = compute_file_id(stat_res)
        file_size = stat_res.st_size

        cursor_reset = False
        if state.file_id is not None and current_file_id != state.file_id:
            # File was rotated / replaced with a new inode or file index.
            state.offset = 0
            state.parser = TracebackStreamParser(
                project=state.source.project,
                source="file_monitor",
                allowed_levels=self._allowed_levels,
            )
            cursor_reset = True
        elif file_size < state.offset:
            # File was truncated in place (e.g., copytruncate).
            state.offset = 0
            state.parser = TracebackStreamParser(
                project=state.source.project,
                source="file_monitor",
                allowed_levels=self._allowed_levels,
            )
            cursor_reset = True

        if file_size == state.offset:
            if cursor_reset or state.file_id != current_file_id:
                state.file_id = current_file_id
                self._repo.update_log_source_cursor(
                    state.source.id, state.offset, current_file_id
                )
            return 0

        try:
            with open(path, "rb") as fh:
                fh.seek(state.offset)
                chunk = fh.read(self._max_bytes_per_poll)
        except OSError as exc:
            self._collector.report_internal_error(
                f"Failed reading monitored log file {path}", exc
            )
            return 0

        if not chunk:
            return 0

        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            # Wait for line termination unless chunk reached max buffer size.
            if len(chunk) < self._max_bytes_per_poll:
                return 0
            complete_bytes = chunk
        else:
            complete_bytes = chunk[: last_nl + 1]

        text = complete_bytes.decode("utf-8", errors="replace")
        emitted = 0
        for line in text.splitlines(keepends=True):
            for event in state.parser.feed_line(line):
                if self._collector.submit(event):
                    emitted += 1

        state.offset += len(complete_bytes)
        state.file_id = current_file_id
        self._repo.update_log_source_cursor(
            state.source.id, state.offset, current_file_id
        )
        return emitted
