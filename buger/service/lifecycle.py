"""Process locking, PID tracking, liveness checks, and crash recovery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import errno
import json
import os
from pathlib import Path
import ctypes

from buger.config.settings import BugerSettings
from buger.core.models import format_utc_iso, parse_utc_iso, utc_now

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@dataclass(frozen=True, slots=True)
class PidInfo:
    """Metadata persisted in the daemon PID file."""

    pid: int
    started_at: datetime


@dataclass(frozen=True, slots=True)
class ServiceStatus:
    """Current runtime status of the Buger background collector."""

    running: bool
    pid: int | None
    started_at: datetime | None
    lock_held: bool
    stale_recovered: bool = False


def get_stop_flag_path(settings: BugerSettings) -> Path:
    """Return path to the graceful shutdown signal file."""
    return settings.data_dir / "buger.stop"


def is_process_alive(pid: int) -> bool:
    """Return True if a process with the given OS PID appears to be running."""
    if pid <= 0:
        return False

    if os.name == "nt":
        synchronize_and_query = 0x00100000 | 0x1000
        still_active = 259
        wait_timeout = 0x00000102
        error_access_denied = 5

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(synchronize_and_query, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == error_access_denied
        try:
            wait_rc = kernel32.WaitForSingleObject(handle, 0)
            if wait_rc == wait_timeout:
                return True
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == still_active
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        if exc.errno == errno.EPERM:
            return True
        return False
    return True


class ProcessLock:
    """Cross-platform non-blocking exclusive OS file lock."""

    def __init__(self, lock_path: Path | str) -> None:
        self._lock_path = Path(lock_path)
        self._fd: int | None = None

    @property
    def is_acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        """Attempt to acquire the lock without blocking; return True on success."""
        if self._fd is not None:
            return True

        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False

        self._fd = fd
        return True

    def release(self) -> None:
        """Release the OS file lock and close the underlying descriptor."""
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> ProcessLock:
        if not self.acquire():
            raise RuntimeError(f"Could not acquire process lock: {self._lock_path}")
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()


def is_lock_held(lock_path: Path | str) -> bool:
    """Probe whether another process currently holds the collector lock."""
    probe = ProcessLock(lock_path)
    if probe.acquire():
        probe.release()
        return False
    return True


def write_pid_file(
    pid_path: Path | str,
    pid: int | None = None,
    started_at: datetime | None = None,
) -> PidInfo:
    """Atomically persist PID metadata for the active background collector."""
    path = Path(pid_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    info = PidInfo(
        pid=pid if pid is not None else os.getpid(),
        started_at=started_at or utc_now(),
    )
    payload = json.dumps(
        {
            "pid": info.pid,
            "started_at": format_utc_iso(info.started_at),
        }
    )
    tmp_path = path.with_suffix(".pid.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, path)
    return info


def read_pid_file(pid_path: Path | str) -> PidInfo | None:
    """Read and parse PID metadata if the PID file exists and is valid."""
    path = Path(pid_path)
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return None
        if raw.isdigit():
            return PidInfo(pid=int(raw), started_at=utc_now())
        data = json.loads(raw)
        pid = int(data["pid"])
        started_at = parse_utc_iso(str(data["started_at"]))
        return PidInfo(pid=pid, started_at=started_at)
    except Exception:
        return None


def remove_pid_file(pid_path: Path | str) -> None:
    """Remove the PID file if it exists."""
    try:
        Path(pid_path).unlink(missing_ok=True)
    except OSError:
        pass


def remove_stop_flag(settings: BugerSettings) -> None:
    """Remove the graceful shutdown stop-flag file if present."""
    try:
        get_stop_flag_path(settings).unlink(missing_ok=True)
    except OSError:
        pass


def get_service_status(
    settings: BugerSettings,
    *,
    clean_stale: bool = True,
) -> ServiceStatus:
    """Inspect whether the background collector is running and recover stale state."""
    pid_info = read_pid_file(settings.pid_path)
    lock_held = is_lock_held(settings.lock_path)

    if lock_held:
        return ServiceStatus(
            running=True,
            pid=pid_info.pid if pid_info is not None else None,
            started_at=pid_info.started_at if pid_info is not None else None,
            lock_held=True,
            stale_recovered=False,
        )

    stale_recovered = False
    if clean_stale:
        if settings.pid_path.exists():
            remove_pid_file(settings.pid_path)
            stale_recovered = True
        stop_flag = get_stop_flag_path(settings)
        if stop_flag.exists():
            remove_stop_flag(settings)
            stale_recovered = True

    return ServiceStatus(
        running=False,
        pid=None,
        started_at=None,
        lock_held=False,
        stale_recovered=stale_recovered,
    )
