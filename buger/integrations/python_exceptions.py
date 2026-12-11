"""Python uncaught exception-hook integration (`sys` and `threading`) for Buger."""

from __future__ import annotations

from dataclasses import dataclass
import os
import sys
import threading
from types import TracebackType
from typing import Callable

from buger.core.collector import ErrorCollector
from buger.core.parser import parse_exception

SysExceptHook = Callable[
    [type[BaseException], BaseException, TracebackType | None], object
]
ThreadingExceptHook = Callable[[threading.ExceptHookArgs], object]


def _current_process_name() -> str | None:
    if sys.argv and sys.argv[0]:
        return os.path.basename(sys.argv[0]) or None
    return None


@dataclass
class ExceptionHookHandle:
    """Handle allowing callers to cleanly restore previous exception hooks."""

    collector: ErrorCollector
    previous_sys_hook: SysExceptHook
    previous_threading_hook: ThreadingExceptHook | None
    _installed_sys_hook: SysExceptHook
    _installed_threading_hook: ThreadingExceptHook | None
    _uninstalled: bool = False

    def uninstall(self) -> None:
        """Restore the original sys and threading exception hooks."""
        if self._uninstalled:
            return
        if sys.excepthook is self._installed_sys_hook:
            sys.excepthook = self.previous_sys_hook
        if (
            self._installed_threading_hook is not None
            and self.previous_threading_hook is not None
            and threading.excepthook is self._installed_threading_hook
        ):
            threading.excepthook = self.previous_threading_hook
        self._uninstalled = True


def install_exception_hook(
    collector: ErrorCollector,
    *,
    project: str = "default",
    severity: str = "CRITICAL",
    source: str = "python_excepthook",
    ignore_keyboard_interrupt: bool = True,
    hook_threads: bool = True,
    chain_previous: bool = True,
) -> ExceptionHookHandle:
    """Install Buger uncaught exception hooks on sys.excepthook (and threading.excepthook)."""
    previous_sys_hook = sys.excepthook
    previous_threading_hook = threading.excepthook if hook_threads else None
    process_name = _current_process_name()

    def _capture(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        if ignore_keyboard_interrupt and issubclass(exc_type, KeyboardInterrupt):
            return
        try:
            parsed = parse_exception(
                exc_type,
                exc_value,
                exc_tb,
                project=project,
                source=source,
                severity=severity,
                process_id=os.getpid(),
                process_name=process_name,
            )
            # Use synchronous collection because uncaught exceptions may terminate immediately.
            collector.collect(parsed)
        except Exception as exc:
            # Never mask the application's original exception if Buger fails.
            collector.report_internal_error("Exception hook failed to collect error", exc)

    def _sys_hook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        _capture(exc_type, exc_value, exc_tb)
        if chain_previous and previous_sys_hook is not None:
            previous_sys_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = _sys_hook

    installed_threading_hook: ThreadingExceptHook | None = None
    if hook_threads:

        def _threading_hook(args: threading.ExceptHookArgs) -> None:
            if args.exc_value is not None:
                _capture(args.exc_type, args.exc_value, args.exc_traceback)
            if chain_previous and previous_threading_hook is not None:
                previous_threading_hook(args)

        installed_threading_hook = _threading_hook
        threading.excepthook = _threading_hook

    return ExceptionHookHandle(
        collector=collector,
        previous_sys_hook=previous_sys_hook,
        previous_threading_hook=previous_threading_hook,
        _installed_sys_hook=_sys_hook,
        _installed_threading_hook=installed_threading_hook,
    )
