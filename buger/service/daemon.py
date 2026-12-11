"""Cross-platform background collector service runner and lifecycle controls."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Sequence

from buger.config.settings import BugerSettings
from buger.core.collector import ErrorCollector
from buger.core.monitor import MonitoringEngine
from buger.database.connection import initialize_database
from buger.service.lifecycle import (
    ProcessLock,
    get_service_status,
    get_stop_flag_path,
    is_lock_held,
    is_process_alive,
    remove_pid_file,
    remove_stop_flag,
    write_pid_file,
)


@dataclass(frozen=True, slots=True)
class StartCollectorResult:
    """Result of attempting to start the background collector."""

    started: bool
    already_running: bool
    pid: int | None
    stale_recovered: bool
    message: str


@dataclass(frozen=True, slots=True)
class StopCollectorResult:
    """Result of attempting to stop the background collector."""

    stopped: bool
    was_running: bool
    pid: int | None
    message: str


def run_collector_daemon(
    settings: BugerSettings,
    *,
    poll_interval_seconds: float = 0.5,
    ready_event: threading.Event | None = None,
) -> int:
    """Run the collector and monitoring engine in the current process until stopped."""
    settings.ensure_data_dir()
    lock = ProcessLock(settings.lock_path)
    if not lock.acquire():
        return 0

    collector: ErrorCollector | None = None
    engine: MonitoringEngine | None = None
    stop_flag_path = get_stop_flag_path(settings)
    previous_handlers: dict[int, object] = {}

    try:
        remove_stop_flag(settings)

        # Ensure DB exists and passes integrity checks before announcing PID readiness.
        init_conn = initialize_database(
            settings.db_path,
            busy_timeout_ms=settings.busy_timeout_ms,
        )
        init_conn.close()

        collector = ErrorCollector(settings)
        collector.start()
        engine = MonitoringEngine(
            settings,
            collector,
            poll_interval_seconds=poll_interval_seconds,
        )
        engine.initialize()

        if threading.current_thread() is threading.main_thread():
            def _handle_signal(signum: int, frame: object) -> None:
                if engine is not None:
                    engine.request_stop()

            for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    try:
                        previous_handlers[sig] = signal.getsignal(sig)
                        signal.signal(sig, _handle_signal)
                    except (OSError, ValueError):
                        pass

        write_pid_file(settings.pid_path)
        if ready_event is not None:
            ready_event.set()

        engine.run_until_stopped(external_stop_check=stop_flag_path.exists)
        return 0
    except Exception as exc:
        if collector is not None:
            collector.report_internal_error("Collector daemon fatal error", exc)
        raise
    finally:
        for sig, prev in previous_handlers.items():
            try:
                signal.signal(sig, prev)  # type: ignore[arg-type]
            except (OSError, ValueError):
                pass
        if engine is not None:
            engine.shutdown()
        if collector is not None:
            collector.flush(timeout=3.0)
            collector.close()
        remove_pid_file(settings.pid_path)
        remove_stop_flag(settings)
        lock.release()


def _build_daemon_popen_kwargs(settings: BugerSettings) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "cwd": str(settings.data_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        creation_flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        kwargs["creationflags"] = creation_flags
    else:
        kwargs["start_new_session"] = True
    return kwargs


def start_background_collector(
    settings: BugerSettings,
    *,
    timeout: float = 5.0,
    poll_interval_seconds: float = 0.5,
) -> StartCollectorResult:
    """Start the detached background collector if it is not already running."""
    settings.ensure_data_dir()
    status = get_service_status(settings, clean_stale=True)
    if status.running:
        return StartCollectorResult(
            started=False,
            already_running=True,
            pid=status.pid,
            stale_recovered=False,
            message=f"Buger collector is already running (PID {status.pid}).",
        )

    cmd = [
        sys.executable,
        "-m",
        "buger.service.daemon",
        "--data-dir",
        str(settings.data_dir),
        "--db-path",
        str(settings.db_path),
        "--poll-interval",
        str(poll_interval_seconds),
    ]
    popen_kwargs = _build_daemon_popen_kwargs(settings)
    env = os.environ.copy()
    package_root = str(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    existing_pythonpath = env.get("PYTHONPATH", "")
    if package_root not in existing_pythonpath.split(os.pathsep):
        env["PYTHONPATH"] = (
            f"{package_root}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else package_root
        )
    popen_kwargs["env"] = env

    boot_log = open(settings.internal_log_path, "a", encoding="utf-8")
    try:
        popen_kwargs["stderr"] = boot_log
        proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
    finally:
        boot_log.close()

    deadline = time.monotonic() + max(timeout, 0.5)
    while time.monotonic() < deadline:
        current = get_service_status(settings, clean_stale=False)
        if current.running and current.pid is not None:
            if current.pid == proc.pid or is_process_alive(current.pid):
                # Detached daemon intentionally outlives the parent Popen handle.
                proc._child_created = False
                return StartCollectorResult(
                    started=True,
                    already_running=False,
                    pid=current.pid,
                    stale_recovered=status.stale_recovered,
                    message=f"Buger background collector started (PID {current.pid}).",
                )

        exit_code = proc.poll()
        if exit_code is not None:
            # Another concurrent starter may have acquired the lock first.
            concurrent = get_service_status(settings, clean_stale=False)
            if concurrent.running:
                return StartCollectorResult(
                    started=False,
                    already_running=True,
                    pid=concurrent.pid,
                    stale_recovered=status.stale_recovered,
                    message=f"Buger collector is already running (PID {concurrent.pid}).",
                )
            raise RuntimeError(
                f"Buger collector exited unexpectedly with code {exit_code}. "
                f"Check {settings.internal_log_path}."
            )
        time.sleep(0.05)

    raise TimeoutError(
        f"Timed out waiting for Buger collector startup after {timeout:.1f}s."
    )


def stop_background_collector(
    settings: BugerSettings,
    *,
    timeout: float = 5.0,
) -> StopCollectorResult:
    """Signal the running background collector to shut down gracefully."""
    status = get_service_status(settings, clean_stale=True)
    if not status.running:
        return StopCollectorResult(
            stopped=False,
            was_running=False,
            pid=None,
            message="Buger collector is not running.",
        )

    stop_flag = get_stop_flag_path(settings)
    stop_flag.parent.mkdir(parents=True, exist_ok=True)
    stop_flag.write_text("stop\n", encoding="utf-8")

    deadline = time.monotonic() + max(timeout, 0.5)
    while time.monotonic() < deadline:
        lock_active = is_lock_held(settings.lock_path)
        pid_alive = is_process_alive(status.pid) if status.pid is not None else False
        if not lock_active and not pid_alive:
            remove_stop_flag(settings)
            remove_pid_file(settings.pid_path)
            return StopCollectorResult(
                stopped=True,
                was_running=True,
                pid=status.pid,
                message=f"Buger collector (PID {status.pid}) stopped gracefully.",
            )
        time.sleep(0.05)

    return StopCollectorResult(
        stopped=False,
        was_running=True,
        pid=status.pid,
        message=f"Timed out waiting for Buger collector (PID {status.pid}) to stop.",
    )


def _parse_daemon_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="buger-daemon",
        description="Internal entry point for the Buger background collector.",
    )
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--poll-interval", type=float, default=0.5)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_daemon_args(argv)
    settings = BugerSettings.load(data_dir=args.data_dir, db_path=args.db_path)
    return run_collector_daemon(settings, poll_interval_seconds=args.poll_interval)


if __name__ == "__main__":
    raise SystemExit(main())
