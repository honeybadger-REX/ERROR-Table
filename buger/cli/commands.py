"""CLI command implementations and terminal presentation for Buger."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
import sys
import threading
from typing import IO, Sequence

from buger.config.settings import BugerSettings
from buger.core.collector import ErrorCollector
from buger.core.models import ErrorGroup, ErrorOccurrence
from buger.database.connection import initialize_database
from buger.database.repository import ErrorRepository
from buger.integrations.file_monitor import compute_file_id
from buger.integrations.subprocess_monitor import run_monitored_process
from buger.service.daemon import (
    start_background_collector,
    stop_background_collector,
)
from buger.service.lifecycle import get_service_status


def _truncate(text: str, max_len: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_len:
        return collapsed
    if max_len <= 3:
        return collapsed[:max_len]
    return collapsed[: max_len - 3] + "..."


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")


def _format_watch_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _render_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            if len(cell) > widths[idx]:
                widths[idx] = len(cell)

    def _format_row(values: Sequence[str]) -> str:
        return " | ".join(val.ljust(widths[idx]) for idx, val in enumerate(values))

    header_line = _format_row(headers)
    separator_line = "-+-".join("-" * w for w in widths)
    body_lines = [_format_row(row) for row in rows]
    return "\n".join([header_line, separator_line, *body_lines])


def _format_group_row(group: ErrorGroup, *, max_message_width: int = 44) -> list[str]:
    return [
        str(group.id),
        _truncate(group.error_type, 24),
        _truncate(group.normalized_message, max_message_width),
        _truncate(group.project, 18),
        _truncate(group.module or "-", 20),
        _format_ts(group.first_seen_at),
        _format_ts(group.last_seen_at),
        str(group.occurrence_count),
        group.status,
    ]


def cmd_start(
    settings: BugerSettings,
    *,
    out: IO[str] | None = None,
) -> int:
    """Start the Buger background collector daemon."""
    stream = out if out is not None else sys.stdout
    result = start_background_collector(settings)
    if result.stale_recovered:
        print("Recovered stale collector state from an unexpected shutdown.", file=stream)
    print(result.message, file=stream)
    print(f"Database: {settings.db_path}", file=stream)
    return 0


def cmd_status(
    settings: BugerSettings,
    *,
    out: IO[str] | None = None,
) -> int:
    """Display background collector status and SQLite database statistics."""
    stream = out if out is not None else sys.stdout
    service = get_service_status(settings, clean_stale=True)

    db_exists = settings.db_path.exists()
    conn = initialize_database(settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
    try:
        repo = ErrorRepository(conn)
        stats = repo.get_database_stats()
        enabled_sources = len(repo.list_enabled_log_sources())
    finally:
        conn.close()

    db_size_bytes = settings.db_path.stat().st_size if settings.db_path.exists() else 0
    state_label = "running" if service.running else "stopped"

    print(f"Collector status : {state_label}", file=stream)
    if service.running and service.pid is not None:
        print(f"Collector PID    : {service.pid}", file=stream)
        if service.started_at is not None:
            print(f"Started at (UTC) : {_format_watch_ts(service.started_at)}", file=stream)
    if service.stale_recovered:
        print("Recovery note    : cleaned stale PID/stop state from previous run", file=stream)

    print(f"Data directory   : {settings.data_dir}", file=stream)
    print(f"Database path    : {settings.db_path} ({'existing' if db_exists else 'initialized'}, {db_size_bytes} bytes)", file=stream)
    print(f"Monitored logs   : {enabled_sources} enabled source(s)", file=stream)
    print(
        f"Error groups     : {stats.total_groups} total "
        f"({stats.open_groups} open, {stats.resolved_groups} resolved, {stats.ignored_groups} ignored)",
        file=stream,
    )
    print(f"Occurrences      : {stats.total_occurrences}", file=stream)
    print(f"Projects         : {stats.distinct_projects}", file=stream)
    latest_str = (
        _format_watch_ts(stats.latest_occurrence_at)
        if stats.latest_occurrence_at is not None
        else "none"
    )
    print(f"Latest error UTC : {latest_str}", file=stream)
    return 0


def cmd_stop(
    settings: BugerSettings,
    *,
    out: IO[str] | None = None,
) -> int:
    """Gracefully stop the running background collector."""
    stream = out if out is not None else sys.stdout
    result = stop_background_collector(settings)
    print(result.message, file=stream)
    if result.was_running and not result.stopped:
        return 1
    return 0


def cmd_table(
    settings: BugerSettings,
    *,
    limit: int = 20,
    page: int = 1,
    offset: int | None = None,
    project: str | None = None,
    status: str | None = None,
    error_type: str | None = None,
    severity: str | None = None,
    out: IO[str] | None = None,
    err: IO[str] | None = None,
) -> int:
    """Render recorded error groups ordered by last_seen_at DESC."""
    stream = out if out is not None else sys.stdout
    err_stream = err if err is not None else sys.stderr

    if limit < 1:
        print("Error: --limit must be >= 1.", file=err_stream)
        return 2
    if page < 1:
        print("Error: --page must be >= 1.", file=err_stream)
        return 2
    effective_offset = offset if offset is not None else (page - 1) * limit
    if effective_offset < 0:
        print("Error: --offset must be >= 0.", file=err_stream)
        return 2

    conn = initialize_database(settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
    try:
        repo = ErrorRepository(conn)
        try:
            total = repo.count_error_groups(
                project=project,
                status=status,
                error_type=error_type,
                severity=severity,
            )
            groups = repo.list_error_groups(
                limit=limit,
                offset=effective_offset,
                project=project,
                status=status,
                error_type=error_type,
                severity=severity,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=err_stream)
            return 2
    finally:
        conn.close()

    if total == 0:
        has_filters = any(v is not None for v in (project, status, error_type, severity))
        msg = (
            "No error groups match the specified filters."
            if has_filters
            else "No errors recorded yet."
        )
        print(msg, file=stream)
        return 0

    if not groups:
        total_pages = max(1, math.ceil(total / limit))
        print(
            f"No rows on this page (total {total} error group(s), {total_pages} page(s) at limit={limit}).",
            file=stream,
        )
        return 0

    headers = (
        "ID",
        "TYPE",
        "MESSAGE",
        "PROJECT",
        "MODULE",
        "FIRST SEEN (UTC)",
        "LAST SEEN (UTC)",
        "COUNT",
        "STATUS",
    )
    rows = [_format_group_row(g) for g in groups]
    print(_render_table(headers, rows), file=stream)

    start_idx = effective_offset + 1
    end_idx = effective_offset + len(groups)
    current_page = (effective_offset // limit) + 1
    total_pages = max(1, math.ceil(total / limit))
    print(
        f"\nShowing {start_idx}-{end_idx} of {total} error group(s) "
        f"(page {current_page}/{total_pages}, limit={limit}).",
        file=stream,
    )
    return 0


def _format_watch_line(occ: ErrorOccurrence, group_project: str | None = None) -> str:
    proj = group_project or "-"
    location = Path(occ.file_path).name if occ.file_path else occ.source
    if occ.line_number is not None and occ.file_path:
        location = f"{location}:{occ.line_number}"
    msg = _truncate(occ.original_message, 120)
    return (
        f"[{_format_watch_ts(occ.timestamp)} UTC] "
        f"[{occ.severity}] [{proj}] [{location}] {msg}"
    )


def cmd_watch(
    settings: BugerSettings,
    *,
    interval: float = 0.5,
    project: str | None = None,
    severity: str | None = None,
    tail: int = 0,
    out: IO[str] | None = None,
    err: IO[str] | None = None,
    stop_event: threading.Event | None = None,
    max_iterations: int | None = None,
) -> int:
    """Continuously display newly collected errors using bounded-interval polling."""
    stream = out if out is not None else sys.stdout
    err_stream = err if err is not None else sys.stderr

    if interval <= 0:
        print("Error: --interval must be > 0.", file=err_stream)
        return 2
    if tail < 0:
        print("Error: --tail must be >= 0.", file=err_stream)
        return 2

    poll_interval = max(interval, 0.2)
    stop_signal = stop_event if stop_event is not None else threading.Event()
    group_project_cache: dict[int, str] = {}

    conn = initialize_database(settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
    try:
        repo = ErrorRepository(conn)

        def _project_for(occ: ErrorOccurrence) -> str:
            if project is not None:
                return project
            cached = group_project_cache.get(occ.error_group_id)
            if cached is None:
                group = repo.get_group_by_id(occ.error_group_id)
                cached = group.project if group is not None else "-"
                group_project_cache[occ.error_group_id] = cached
            return cached

        try:
            if tail > 0:
                initial = list(
                    reversed(
                        repo.list_recent_occurrences(
                            limit=tail,
                            project=project,
                            severity=severity,
                        )
                    )
                )
                for occ in initial:
                    print(_format_watch_line(occ, _project_for(occ)), file=stream, flush=True)
                last_id = initial[-1].id if initial else 0
            else:
                latest = repo.list_recent_occurrences(limit=1)
                last_id = latest[0].id if latest else 0
        except ValueError as exc:
            print(f"Error: {exc}", file=err_stream)
            return 2

        print(
            f"Watching for new errors every {poll_interval:.2f}s (Ctrl+C to stop)...",
            file=stream,
            flush=True,
        )

        iterations = 0
        try:
            while not stop_signal.is_set():
                if max_iterations is not None and iterations >= max_iterations:
                    break
                iterations += 1

                new_items = repo.list_recent_occurrences(
                    limit=100,
                    after_id=last_id,
                    project=project,
                    severity=severity,
                )
                for occ in new_items:
                    print(_format_watch_line(occ, _project_for(occ)), file=stream, flush=True)
                    last_id = max(last_id, occ.id)

                if max_iterations is not None and iterations >= max_iterations:
                    break
                stop_signal.wait(poll_interval)
        except KeyboardInterrupt:
            print("\nStopped watching.", file=stream)
    finally:
        conn.close()

    return 0


def cmd_run(
    settings: BugerSettings,
    command: Sequence[str],
    *,
    project: str = "default",
    unbuffered: bool = False,
    include_warnings: bool = False,
    stdout_stream: IO[str] | None = None,
    stderr_stream: IO[str] | None = None,
) -> int:
    """Execute and monitor a command, capturing stdout/stderr and preserving exit code."""
    err_stream = stderr_stream if stderr_stream is not None else sys.stderr
    cleaned_cmd = list(command)
    if cleaned_cmd and cleaned_cmd[0] == "--":
        cleaned_cmd = cleaned_cmd[1:]
    if not cleaned_cmd:
        print("Error: specify a command to run, e.g. `buger run -- python app.py`.", file=err_stream)
        return 2

    allowed_levels = (
        ("WARNING", "ERROR", "CRITICAL")
        if include_warnings
        else ("ERROR", "CRITICAL")
    )

    with ErrorCollector(settings) as collector:
        try:
            exit_code = run_monitored_process(
                cleaned_cmd,
                collector=collector,
                project=project,
                allowed_levels=allowed_levels,
                passthrough=True,
                stdout_stream=stdout_stream,
                stderr_stream=stderr_stream,
                unbuffered_python=unbuffered,
            )
        except FileNotFoundError:
            print(f"Error: command not found: {cleaned_cmd[0]}", file=err_stream)
            return 127
        finally:
            collector.flush(timeout=3.0)

    return exit_code


def cmd_sources_add(
    settings: BugerSettings,
    path: str,
    *,
    project: str = "default",
    from_end: bool = False,
    out: IO[str] | None = None,
) -> int:
    """Register a log file for monitoring by the background collector."""
    stream = out if out is not None else sys.stdout
    target_path = Path(path).expanduser().resolve()
    initial_offset = 0
    initial_file_id: str | None = None

    if from_end and target_path.exists():
        stat_res = target_path.stat()
        initial_offset = stat_res.st_size
        initial_file_id = compute_file_id(stat_res)

    conn = initialize_database(settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
    try:
        src = ErrorRepository(conn).register_log_source(
            target_path,
            project=project,
            initial_offset=initial_offset,
            initial_file_id=initial_file_id,
        )
    finally:
        conn.close()

    print(
        f"Registered log source #{src.id}: {src.target} (project={src.project})",
        file=stream,
    )
    return 0


def cmd_sources_list(
    settings: BugerSettings,
    *,
    out: IO[str] | None = None,
) -> int:
    """List enabled log-file monitoring sources."""
    stream = out if out is not None else sys.stdout
    conn = initialize_database(settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
    try:
        sources = ErrorRepository(conn).list_enabled_log_sources()
    finally:
        conn.close()

    if not sources:
        print("No monitored log sources configured.", file=stream)
        return 0

    headers = ("ID", "PROJECT", "OFFSET", "PATH")
    rows = [
        [str(s.id), _truncate(s.project, 20), str(s.last_offset), s.target]
        for s in sources
    ]
    print(_render_table(headers, rows), file=stream)
    return 0


def cmd_sources_remove(
    settings: BugerSettings,
    path: str,
    *,
    out: IO[str] | None = None,
) -> int:
    """Disable monitoring for a previously registered log file."""
    stream = out if out is not None else sys.stdout
    target_path = Path(path).expanduser().resolve()
    conn = initialize_database(settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
    try:
        removed = ErrorRepository(conn).disable_log_source(target_path)
    finally:
        conn.close()

    if removed:
        print(f"Disabled log source: {target_path}", file=stream)
        return 0
    print(f"Log source was not enabled: {target_path}", file=stream)
    return 1
