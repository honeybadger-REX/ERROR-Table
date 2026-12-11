"""Per-user configuration and filesystem path resolution for Buger."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys

APP_DIR_NAME_TITLE = "Buger"
APP_DIR_NAME_LOWER = "buger"


def get_default_data_dir() -> Path:
    """Return the platform-appropriate per-user data directory for Buger."""
    override = os.environ.get("BUGER_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()

    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / APP_DIR_NAME_TITLE
        return Path.home() / "AppData" / "Local" / APP_DIR_NAME_TITLE

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME_TITLE

    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    if xdg_data_home:
        return Path(xdg_data_home).expanduser() / APP_DIR_NAME_LOWER
    return Path.home() / ".local" / "share" / APP_DIR_NAME_LOWER


def get_default_db_path(data_dir: Path | None = None) -> Path:
    """Return the SQLite database path independent of the working directory."""
    override = os.environ.get("BUGER_DB_PATH")
    if override:
        return Path(override).expanduser().resolve()

    base_dir = data_dir if data_dir is not None else get_default_data_dir()
    return base_dir / "buger.db"


@dataclass(frozen=True, slots=True)
class BugerSettings:
    """Immutable configuration settings for Buger."""

    data_dir: Path
    db_path: Path
    pid_path: Path
    lock_path: Path
    internal_log_path: Path
    busy_timeout_ms: int = 5000

    @classmethod
    def load(
        cls,
        *,
        data_dir: Path | str | None = None,
        db_path: Path | str | None = None,
        busy_timeout_ms: int = 5000,
    ) -> BugerSettings:
        """Build settings from explicit overrides, environment variables, or OS defaults."""
        resolved_data_dir = (
            Path(data_dir).expanduser().resolve()
            if data_dir is not None
            else get_default_data_dir()
        )
        resolved_db_path = (
            Path(db_path).expanduser().resolve()
            if db_path is not None
            else get_default_db_path(resolved_data_dir)
        )
        return cls(
            data_dir=resolved_data_dir,
            db_path=resolved_db_path,
            pid_path=resolved_data_dir / "buger.pid",
            lock_path=resolved_data_dir / "buger.lock",
            internal_log_path=resolved_data_dir / "buger-internal.log",
            busy_timeout_ms=busy_timeout_ms,
        )

    def ensure_data_dir(self) -> None:
        """Create the per-user application data directory if it does not exist."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
