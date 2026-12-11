"""Standardized error data models and UTC timestamp helpers for Buger."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import PurePosixPath, PureWindowsPath
import uuid

VALID_SEVERITIES = ("WARNING", "ERROR", "CRITICAL")
VALID_GROUP_STATUSES = ("open", "resolved", "ignored")
UTC_ISO_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def normalize_utc_datetime(value: datetime | str | None) -> datetime:
    """Convert a datetime or ISO-8601 string into a UTC-aware datetime."""
    if value is None:
        return utc_now()
    if isinstance(value, str):
        parsed = parse_utc_iso(value)
        return parsed
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc_iso(value: datetime | str | None) -> str:
    """Format a datetime or ISO string as fixed-width UTC ISO-8601 for SQLite sorting."""
    dt = normalize_utc_datetime(value)
    return dt.strftime(UTC_ISO_FORMAT)


def parse_utc_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(slots=True)
class ErrorRecord:
    """Standardized error event ready for persistence in SQLite."""

    error_type: str
    original_message: str
    fingerprint: str
    source: str
    normalized_message: str | None = None
    project: str = "default"
    module: str | None = None
    severity: str = "ERROR"
    timestamp: datetime = field(default_factory=utc_now)
    error_uid: str = field(default_factory=lambda: str(uuid.uuid4()))
    traceback: str | None = None
    process_id: int | None = None
    process_name: str | None = None
    language: str | None = None
    file_path: str | None = None
    function_name: str | None = None
    line_number: int | None = None

    def __post_init__(self) -> None:
        self.error_type = self.error_type.strip()
        if not self.error_type:
            raise ValueError("error_type must not be empty")

        self.fingerprint = self.fingerprint.strip()
        if not self.fingerprint:
            raise ValueError("fingerprint must not be empty")

        self.source = self.source.strip()
        if not self.source:
            raise ValueError("source must not be empty")

        self.error_uid = self.error_uid.strip()
        if not self.error_uid:
            raise ValueError("error_uid must not be empty")

        self.severity = self.severity.strip().upper()
        if self.severity not in VALID_SEVERITIES:
            raise ValueError(
                f"Invalid severity {self.severity!r}; expected one of {VALID_SEVERITIES}"
            )

        self.project = self.project.strip() or "default"
        self.timestamp = normalize_utc_datetime(self.timestamp)

        if self.normalized_message is None:
            self.normalized_message = self.original_message

        if self.module is not None:
            self.module = self.module.strip() or None
        if self.module is None and self.file_path:
            cleaned_path = self.file_path.strip()
            if cleaned_path:
                pure_path = (
                    PureWindowsPath(cleaned_path)
                    if "\\" in cleaned_path
                    else PurePosixPath(cleaned_path)
                )
                self.module = pure_path.name or None

        if self.line_number is not None and self.line_number < 0:
            raise ValueError("line_number must be non-negative")


@dataclass(frozen=True, slots=True)
class ErrorGroup:
    """Recurring error group stored in the `error_groups` table."""

    id: int
    fingerprint: str
    error_type: str
    normalized_message: str
    project: str
    module: str | None
    first_seen_at: datetime
    last_seen_at: datetime
    occurrence_count: int
    status: str


@dataclass(frozen=True, slots=True)
class ErrorOccurrence:
    """Individual error occurrence stored in the `error_occurrences` table."""

    id: int
    error_group_id: int
    error_uid: str
    timestamp: datetime
    original_message: str
    traceback: str | None
    process_id: int | None
    process_name: str | None
    source: str
    severity: str
    language: str | None
    file_path: str | None
    function_name: str | None
    line_number: int | None


@dataclass(frozen=True, slots=True)
class RecordedErrorResult:
    """Result returned when persisting an ErrorRecord."""

    group_id: int
    occurrence_id: int
    error_uid: str
    is_new_group: bool


@dataclass(frozen=True, slots=True)
class DatabaseStats:
    """Aggregate statistics retrieved from SQLite."""

    total_groups: int
    open_groups: int
    resolved_groups: int
    ignored_groups: int
    total_occurrences: int
    distinct_projects: int
    latest_occurrence_at: datetime | None


@dataclass(frozen=True, slots=True)
class MonitoredSource:
    """Persistent configuration and cursor state for a monitored log source."""

    id: int
    source_type: str
    target: str
    project: str
    last_offset: int
    last_file_id: str | None
    enabled: bool
    created_at: datetime
    updated_at: datetime
