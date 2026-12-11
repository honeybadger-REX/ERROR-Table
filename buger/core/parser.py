"""Pure parsing utilities for Python exceptions, tracebacks, and log lines."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import os
import re
import traceback
from types import TracebackType

from buger.core.models import utc_now

_TB_HEADER_RE = re.compile(r"Traceback \(most recent call last\):\s*$")
_TB_CHAIN_RE = re.compile(
    r"^(?:During handling of the above exception, another exception occurred:|"
    r"The above exception was the direct cause of the following exception:)\s*$"
)
_TB_FRAME_RE = re.compile(
    r'^\s*File "(?P<file>[^"]+)", line (?P<line>\d+), in (?P<func>.+?)\s*$'
)
_TB_EXC_LINE_RE = re.compile(
    r"^(?P<etype>[A-Za-z_][A-Za-z0-9_.]*)(?::\s*(?P<msg>.*))?$"
)
_LOG_LEVEL_RE = re.compile(
    r"^(?:(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s+)?"
    r"(?:\[(?P<bracket_level>CRITICAL|ERROR|WARNING|INFO|DEBUG)\]|"
    r"(?P<plain_level>CRITICAL|ERROR|WARNING|INFO|DEBUG)(?=\s*[:|\-|\s]))"
    r"(?:\s*[:\-|]\s*|\s+)(?P<body>.+?)\s*$"
)
_EMBEDDED_EXC_RE = re.compile(
    r"^(?P<etype>[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Interrupt|Exit)):\s*(?P<msg>.+)$"
)


@dataclass(slots=True)
class ParsedError:
    """Normalized-ready parsed error event prior to fingerprinting and storage."""

    error_type: str
    original_message: str
    source: str
    project: str = "default"
    severity: str = "ERROR"
    timestamp: datetime = field(default_factory=utc_now)
    traceback: str | None = None
    process_id: int | None = None
    process_name: str | None = None
    language: str | None = "python"
    file_path: str | None = None
    function_name: str | None = None
    line_number: int | None = None
    module: str | None = None


def extract_traceback_location(
    tb: TracebackType | None,
) -> tuple[str | None, str | None, int | None]:
    """Return (file_path, function_name, line_number) from the innermost traceback frame."""
    if tb is None:
        return None, None, None
    frames = traceback.extract_tb(tb)
    if not frames:
        return None, None, None
    last_frame = frames[-1]
    return last_frame.filename, last_frame.name, int(last_frame.lineno)


def parse_exception(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
    *,
    project: str = "default",
    source: str = "python_excepthook",
    severity: str = "ERROR",
    process_id: int | None = None,
    process_name: str | None = None,
    timestamp: datetime | None = None,
) -> ParsedError:
    """Parse a live Python exception tuple into a ParsedError."""
    formatted_tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb)).rstrip()
    file_path, function_name, line_number = extract_traceback_location(exc_tb)
    error_type = exc_type.__name__
    message = str(exc_value).strip() or error_type

    return ParsedError(
        error_type=error_type,
        original_message=message,
        source=source,
        project=project,
        severity=severity,
        timestamp=timestamp or utc_now(),
        traceback=formatted_tb or None,
        process_id=process_id if process_id is not None else os.getpid(),
        process_name=process_name,
        language="python",
        file_path=file_path,
        function_name=function_name,
        line_number=line_number,
    )


def parse_traceback_text(
    tb_text: str,
    *,
    project: str = "default",
    source: str = "file_monitor",
    severity: str = "ERROR",
    process_id: int | None = None,
    process_name: str | None = None,
    timestamp: datetime | None = None,
) -> ParsedError | None:
    """Parse a Python traceback text block into a ParsedError."""
    stripped = tb_text.strip("\r\n")
    if not stripped:
        return None

    lines = stripped.splitlines()
    if not any(_TB_HEADER_RE.search(line) for line in lines):
        return None

    file_path: str | None = None
    function_name: str | None = None
    line_number: int | None = None
    exception_line: str | None = None

    for line in lines:
        frame_match = _TB_FRAME_RE.match(line)
        if frame_match:
            file_path = frame_match.group("file")
            line_number = int(frame_match.group("line"))
            function_name = frame_match.group("func").strip()
            continue

        if (
            line
            and not line.startswith(" ")
            and not _TB_HEADER_RE.search(line)
            and not _TB_CHAIN_RE.match(line)
        ):
            exception_line = line.strip()

    if not exception_line:
        return None

    exc_match = _TB_EXC_LINE_RE.match(exception_line)
    if exc_match:
        raw_type = exc_match.group("etype")
        error_type = raw_type.rsplit(".", 1)[-1]
        raw_msg = exc_match.group("msg")
        original_message = raw_msg.strip() if raw_msg and raw_msg.strip() else error_type
    else:
        error_type = "TracebackError"
        original_message = exception_line

    return ParsedError(
        error_type=error_type,
        original_message=original_message,
        source=source,
        project=project,
        severity=severity,
        timestamp=timestamp or utc_now(),
        traceback=stripped,
        process_id=process_id,
        process_name=process_name,
        language="python",
        file_path=file_path,
        function_name=function_name,
        line_number=line_number,
    )


def parse_log_line(
    line: str,
    *,
    allowed_levels: tuple[str, ...] = ("ERROR", "CRITICAL"),
    project: str = "default",
    source: str = "file_monitor",
    process_id: int | None = None,
    process_name: str | None = None,
    timestamp: datetime | None = None,
) -> ParsedError | None:
    """Parse a single log line if it represents a supported error severity level."""
    cleaned = line.strip()
    if not cleaned:
        return None

    match = _LOG_LEVEL_RE.match(cleaned)
    if not match:
        return None

    level = (match.group("bracket_level") or match.group("plain_level") or "").upper()
    if level not in allowed_levels:
        return None

    body = match.group("body").strip()
    embedded = _EMBEDDED_EXC_RE.match(body)
    if embedded:
        error_type = embedded.group("etype").rsplit(".", 1)[-1]
        message = embedded.group("msg").strip()
    else:
        error_type = f"Log{level.title()}"
        message = body

    return ParsedError(
        error_type=error_type,
        original_message=message,
        source=source,
        project=project,
        severity=level,
        timestamp=timestamp or utc_now(),
        traceback=None,
        process_id=process_id,
        process_name=process_name,
        language=None,
    )


class TracebackStreamParser:
    """Stateful line-by-line parser that groups multi-line Python tracebacks."""

    def __init__(
        self,
        *,
        project: str = "default",
        source: str = "file_monitor",
        allowed_levels: tuple[str, ...] = ("ERROR", "CRITICAL"),
        process_id: int | None = None,
        process_name: str | None = None,
    ) -> None:
        self._project = project
        self._source = source
        self._allowed_levels = tuple(lvl.upper() for lvl in allowed_levels)
        self._process_id = process_id
        self._process_name = process_name
        self._tb_lines: list[str] = []
        self._in_traceback = False
        self._saw_frame = False

    def feed_line(self, line: str) -> list[ParsedError]:
        """Consume a single line and emit any completed ParsedError objects."""
        raw_line = line.rstrip("\r\n")
        events: list[ParsedError] = []

        if _TB_HEADER_RE.search(raw_line):
            if self._in_traceback and self._tb_lines:
                flushed = self.flush()
                if flushed is not None:
                    events.append(flushed)
            self._in_traceback = True
            self._saw_frame = False
            self._tb_lines = [raw_line]
            return events

        if self._in_traceback:
            if _TB_CHAIN_RE.match(raw_line):
                self._tb_lines.append(raw_line)
                return events

            if _TB_FRAME_RE.match(raw_line):
                self._saw_frame = True
                self._tb_lines.append(raw_line)
                return events

            if raw_line.startswith((" ", "\t")) or not raw_line.strip():
                self._tb_lines.append(raw_line)
                return events

            if self._saw_frame and _TB_EXC_LINE_RE.match(raw_line.strip()):
                self._tb_lines.append(raw_line)
                parsed = parse_traceback_text(
                    "\n".join(self._tb_lines),
                    project=self._project,
                    source=self._source,
                    process_id=self._process_id,
                    process_name=self._process_name,
                )
                self._reset_traceback()
                if parsed is not None:
                    events.append(parsed)
                return events

            flushed = self.flush()
            if flushed is not None:
                events.append(flushed)

        single = parse_log_line(
            raw_line,
            allowed_levels=self._allowed_levels,
            project=self._project,
            source=self._source,
            process_id=self._process_id,
            process_name=self._process_name,
        )
        if single is not None:
            events.append(single)
        return events

    def flush(self) -> ParsedError | None:
        """Flush any buffered traceback block at EOF or idle timeout."""
        if not self._in_traceback or not self._tb_lines:
            self._reset_traceback()
            return None
        tb_text = "\n".join(self._tb_lines)
        self._reset_traceback()
        return parse_traceback_text(
            tb_text,
            project=self._project,
            source=self._source,
            process_id=self._process_id,
            process_name=self._process_name,
        )

    def _reset_traceback(self) -> None:
        self._tb_lines = []
        self._in_traceback = False
        self._saw_frame = False
