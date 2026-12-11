"""Argparse CLI entry point for Buger."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from buger import __version__
from buger.cli.commands import (
    cmd_run,
    cmd_sources_add,
    cmd_sources_list,
    cmd_sources_remove,
    cmd_start,
    cmd_status,
    cmd_stop,
    cmd_table,
    cmd_watch,
)
from buger.config.settings import BugerSettings
from buger.database.connection import DatabaseIntegrityError


def build_parser() -> argparse.ArgumentParser:
    """Construct the Buger CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="buger",
        description="Buger — The Programmer's Error Book (local-first error collector).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Override per-user Buger data directory.",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Override SQLite database file path.",
    )

    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser(
        "status",
        help="Show background collector status and database information.",
    )
    subparsers.add_parser(
        "stop",
        help="Gracefully stop the background collector.",
    )

    table_parser = subparsers.add_parser(
        "table",
        help="Display recorded recurring error groups.",
    )
    table_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum number of error groups per page (default: 20).",
    )
    table_parser.add_argument(
        "--page",
        type=int,
        default=1,
        help="1-based page number for pagination (default: 1).",
    )
    table_parser.add_argument(
        "--offset",
        type=int,
        default=None,
        help="Explicit row offset (overrides --page).",
    )
    table_parser.add_argument("--project", default=None, help="Filter by project name.")
    table_parser.add_argument(
        "--status",
        default=None,
        choices=["open", "resolved", "ignored"],
        help="Filter by group status.",
    )
    table_parser.add_argument(
        "--type",
        dest="error_type",
        default=None,
        help="Filter by exact error type (e.g. ValueError).",
    )
    table_parser.add_argument(
        "--severity",
        default=None,
        choices=["WARNING", "ERROR", "CRITICAL"],
        help="Filter groups having occurrences of the given severity.",
    )

    watch_parser = subparsers.add_parser(
        "watch",
        help="Continuously display newly collected errors.",
    )
    watch_parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="Polling interval in seconds (minimum: 0.2, default: 0.5).",
    )
    watch_parser.add_argument("--project", default=None, help="Filter by project name.")
    watch_parser.add_argument(
        "--severity",
        default=None,
        choices=["WARNING", "ERROR", "CRITICAL"],
        help="Filter by occurrence severity.",
    )
    watch_parser.add_argument(
        "--tail",
        type=int,
        default=0,
        help="Show the last N recorded occurrences before watching (default: 0).",
    )

    run_parser = subparsers.add_parser(
        "run",
        help="Execute and monitor a process, capturing stdout and stderr.",
    )
    run_parser.add_argument(
        "--project",
        default="default",
        help="Project name associated with errors from this command (default: default).",
    )
    run_parser.add_argument(
        "--unbuffered",
        action="store_true",
        help="Set PYTHONUNBUFFERED=1 for the monitored child process.",
    )
    run_parser.add_argument(
        "--include-warnings",
        action="store_true",
        help="Also collect WARNING level log lines from the process output.",
    )
    run_parser.add_argument(
        "target_command",
        nargs=argparse.REMAINDER,
        help="Command to execute, typically preceded by `--`.",
    )

    sources_parser = subparsers.add_parser(
        "sources",
        help="Manage log files monitored by the background collector.",
    )
    sources_sub = sources_parser.add_subparsers(dest="sources_action", required=True)

    src_add = sources_sub.add_parser("add", help="Register a log file for monitoring.")
    src_add.add_argument("path", help="Path to the log file.")
    src_add.add_argument("--project", default="default", help="Project name.")
    src_add.add_argument(
        "--from-end",
        action="store_true",
        help="Start tailing from current end of file instead of beginning.",
    )

    sources_sub.add_parser("list", help="List enabled log sources.")

    src_rm = sources_sub.add_parser("remove", help="Disable a monitored log file.")
    src_rm.add_argument("path", help="Path to the log file.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and execute the selected Buger CLI command."""
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = BugerSettings.load(data_dir=args.data_dir, db_path=args.db_path)

    try:
        if args.command is None:
            return cmd_start(settings)
        if args.command == "status":
            return cmd_status(settings)
        if args.command == "stop":
            return cmd_stop(settings)
        if args.command == "table":
            return cmd_table(
                settings,
                limit=args.limit,
                page=args.page,
                offset=args.offset,
                project=args.project,
                status=args.status,
                error_type=args.error_type,
                severity=args.severity,
            )
        if args.command == "watch":
            return cmd_watch(
                settings,
                interval=args.interval,
                project=args.project,
                severity=args.severity,
                tail=args.tail,
            )
        if args.command == "run":
            return cmd_run(
                settings,
                args.target_command,
                project=args.project,
                unbuffered=args.unbuffered,
                include_warnings=args.include_warnings,
            )
        if args.command == "sources":
            if args.sources_action == "add":
                return cmd_sources_add(
                    settings,
                    args.path,
                    project=args.project,
                    from_end=args.from_end,
                )
            if args.sources_action == "list":
                return cmd_sources_list(settings)
            if args.sources_action == "remove":
                return cmd_sources_remove(settings, args.path)
    except DatabaseIntegrityError as exc:
        print(f"Database integrity error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Buger error: {exc}", file=sys.stderr)
        return 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
