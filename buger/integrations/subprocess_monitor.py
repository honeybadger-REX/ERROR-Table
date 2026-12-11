"""Streaming subprocess monitor for capturing errors from long-running processes."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import IO, Mapping, Sequence

from buger.core.collector import ErrorCollector
from buger.core.parser import ParsedError, TracebackStreamParser


class SubprocessMonitor:
    """Monitors a child process via streaming stdout/stderr without waiting for exit."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        collector: ErrorCollector,
        project: str = "default",
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        allowed_levels: tuple[str, ...] = ("ERROR", "CRITICAL"),
        passthrough: bool = True,
        stdout_stream: IO[str] | None = None,
        stderr_stream: IO[str] | None = None,
        record_nonzero_exit: bool = True,
        unbuffered_python: bool = False,
    ) -> None:
        if not command:
            raise ValueError("command must not be empty")
        self._command = list(command)
        self._collector = collector
        self._project = project.strip() or "default"
        self._cwd = str(cwd) if cwd is not None else None
        self._env = dict(env) if env is not None else None
        self._allowed_levels = tuple(lvl.upper() for lvl in allowed_levels)
        self._passthrough = passthrough
        self._stdout_stream = stdout_stream if stdout_stream is not None else sys.stdout
        self._stderr_stream = stderr_stream if stderr_stream is not None else sys.stderr
        self._record_nonzero_exit = record_nonzero_exit
        self._unbuffered_python = unbuffered_python

        self._proc: subprocess.Popen[str] | None = None
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._emitted_count = 0
        self._exit_recorded = False

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def emitted_count(self) -> int:
        with self._lock:
            return self._emitted_count

    def start(self) -> int:
        """Launch the child process and begin streaming stdout/stderr immediately."""
        if self._proc is not None:
            raise RuntimeError("SubprocessMonitor has already been started")

        child_env = os.environ.copy() if self._env is None else dict(self._env)
        if self._unbuffered_python:
            child_env.setdefault("PYTHONUNBUFFERED", "1")

        proc = subprocess.Popen(
            self._command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=self._cwd,
            env=child_env,
        )
        self._proc = proc
        process_name = os.path.basename(self._command[0]) or str(self._command[0])

        assert proc.stdout is not None
        assert proc.stderr is not None

        t_out = threading.Thread(
            target=self._consume_stream,
            args=(proc.stdout, self._stdout_stream, process_name, proc.pid, "stdout"),
            name=f"buger-subproc-out-{proc.pid}",
            daemon=True,
        )
        t_err = threading.Thread(
            target=self._consume_stream,
            args=(proc.stderr, self._stderr_stream, process_name, proc.pid, "stderr"),
            name=f"buger-subproc-err-{proc.pid}",
            daemon=True,
        )
        self._threads = [t_out, t_err]
        t_out.start()
        t_err.start()
        return proc.pid

    def poll(self) -> int | None:
        """Return child exit code if terminated, otherwise None."""
        if self._proc is None:
            return None
        return self._proc.poll()

    def wait(self, timeout: float | None = None) -> int:
        """Wait for the monitored child process and its stream readers to finish."""
        if self._proc is None:
            raise RuntimeError("SubprocessMonitor has not been started")

        returncode = self._proc.wait(timeout=timeout)
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._maybe_record_nonzero_exit(returncode)
        return returncode

    def terminate(self, timeout: float = 5.0) -> int:
        """Terminate the monitored process cleanly (killing on timeout) and flush readers."""
        if self._proc is None:
            raise RuntimeError("SubprocessMonitor has not been started")

        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=timeout)

        for thread in self._threads:
            thread.join(timeout=timeout)
        returncode = self._proc.returncode if self._proc.returncode is not None else -1
        self._maybe_record_nonzero_exit(returncode)
        return returncode

    def _consume_stream(
        self,
        pipe: IO[str],
        passthrough_target: IO[str],
        process_name: str,
        pid: int,
        stream_name: str,
    ) -> None:
        parser = TracebackStreamParser(
            project=self._project,
            source="subprocess",
            allowed_levels=self._allowed_levels,
            process_id=pid,
            process_name=process_name,
        )
        try:
            for line in iter(pipe.readline, ""):
                if self._passthrough:
                    try:
                        passthrough_target.write(line)
                        passthrough_target.flush()
                    except Exception:
                        pass

                try:
                    events = parser.feed_line(line)
                    self._submit_events(events)
                except Exception as exc:
                    self._collector.report_internal_error(
                        f"Subprocess {stream_name} parse error", exc
                    )

            flushed = parser.flush()
            if flushed is not None:
                self._submit_events([flushed])
        except Exception as exc:
            self._collector.report_internal_error(
                f"Subprocess {stream_name} stream reader failed", exc
            )
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _submit_events(self, events: list[ParsedError]) -> None:
        for event in events:
            if self._collector.submit(event):
                with self._lock:
                    self._emitted_count += 1

    def _maybe_record_nonzero_exit(self, returncode: int) -> None:
        if not self._record_nonzero_exit or returncode == 0:
            return
        with self._lock:
            if self._exit_recorded or self._emitted_count > 0:
                return
            self._exit_recorded = True

        process_name = os.path.basename(self._command[0]) or str(self._command[0])
        self._collector.submit(
            ParsedError(
                error_type="SubprocessExitError",
                original_message=f"Process {process_name} exited with code {returncode}",
                source="subprocess",
                project=self._project,
                severity="ERROR",
                process_id=self.pid,
                process_name=process_name,
                language=None,
            )
        )


def run_monitored_process(
    command: Sequence[str],
    *,
    collector: ErrorCollector,
    project: str = "default",
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    allowed_levels: tuple[str, ...] = ("ERROR", "CRITICAL"),
    passthrough: bool = True,
    stdout_stream: IO[str] | None = None,
    stderr_stream: IO[str] | None = None,
    unbuffered_python: bool = False,
) -> int:
    """Execute a command under Buger monitoring and preserve its exit code."""
    monitor = SubprocessMonitor(
        command,
        collector=collector,
        project=project,
        cwd=cwd,
        env=env,
        allowed_levels=allowed_levels,
        passthrough=passthrough,
        stdout_stream=stdout_stream,
        stderr_stream=stderr_stream,
        unbuffered_python=unbuffered_python,
    )
    monitor.start()
    return monitor.wait()
