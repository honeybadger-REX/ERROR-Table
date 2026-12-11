# Buger — The Programmer's Error Book

**Buger** is a persistent, local-first error intelligence and logging system built in pure Python with SQLite. Think of it as an automatic, searchable engineering notebook that captures errors across your development workflow, deduplicates recurring failures by deterministic fingerprint, preserves every individual occurrence and stack trace, and lets you inspect history from any directory via the terminal.

---

## Key Features (V1)

- **100% Local-First & Offline**: Built exclusively on Python's standard library (`sqlite3`, `argparse`, `logging`, `subprocess`, `threading`, `hashlib`, `tomllib`). No cloud services, no external database servers, no API keys, and no third-party dependencies.
- **Global CLI (`buger` / `Buger`)**: Stores all data in a per-user application data directory independent of your current working directory:
  - **Windows**: `%LOCALAPPDATA%\Buger`
  - **macOS**: `~/Library/Application Support/Buger`
  - **Linux**: `$XDG_DATA_HOME/buger` (or `~/.local/share/buger`)
  - Override via `BUGER_DATA_DIR`, `BUGER_DB_PATH`, `--data-dir`, or `--db-path`.
- **Relational SQLite Storage & Indexing**:
  - WAL mode, foreign keys (`ON DELETE CASCADE`), `BEGIN IMMEDIATE` transactions, and `PRAGMA quick_check` integrity verification.
  - Separates deduplicated **`error_groups`** (fingerprint, error type, normalized message, project, module, first/last seen UTC timestamps, occurrence count, lifecycle status) from **`error_occurrences`** (preserving every timestamp, original message, full traceback, PID, process name, collection source, and severity).
  - Indexed SQL queries for `ORDER BY last_seen_at DESC`, project/status/type/severity filtering, and `LIMIT`/`OFFSET` pagination without loading the database into memory.
- **Background Collector Service**:
  - Single-instance OS file locking (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX), PID tracking, and stale crash recovery.
  - Detached execution surviving closure of the starting terminal (`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW` on Windows, `start_new_session=True` on POSIX).
  - Graceful shutdown draining the bounded ingestion queue and isolating Buger's own internal diagnostics to `buger-internal.log`.
- **Honest, Explicit Collection Scope**:
  - **Python Logging (`BugerLoggingHandler`)**: Captures `ERROR` and `CRITICAL` logs (extensible to `WARNING`) with full `exc_info` tracebacks and reentrancy protection.
  - **Python Exception Hooks (`install_exception_hook`)**: Hooks `sys.excepthook` and `threading.excepthook`, persisting uncaught exceptions synchronously before chaining to original hooks.
  - **Long-Running Subprocesses (`buger run -- <command>`)**: Streams `stdout` and `stderr` continuously without waiting for exit, parses multi-line tracebacks in real time, and preserves the exact child exit code.
  - **Configured Log Files (`buger sources`)**: Tails registered log files continuously with persisted byte offsets, rotation detection (`st_dev:st_ino`), and truncation handling.
  - *Note*: Buger does not claim OS-wide inspection of arbitrary unrelated processes.

---

## Installation

Buger includes a zero-dependency PEP 517 build backend (`_buger_build.py`), so it installs cleanly offline without `setuptools`:

```powershell
# Standard install
python -m pip install --no-build-isolation .

# Or user-site install on systems without global pip
python -m ensurepip --user
python -m pip install --user --no-build-isolation --no-index --no-deps .

# Editable development install
python -m pip install --no-build-isolation -e .
```

After installation, `buger` (and `Buger`) can be invoked from any working directory. You can also run it directly as a module:

```powershell
python -m buger --help
```

---

## CLI Reference

| Command | Description |
| :--- | :--- |
| `buger` | Initialize the database (if needed) and start the background collector. |
| `buger status` | Display collector running state, PID, database path/size, and error statistics. |
| `buger stop` | Gracefully flush queued errors and stop the background collector. |
| `buger table` | Display recurring error groups ordered by `last_seen_at DESC`. |
| `buger watch` | Continuously poll at bounded intervals and stream newly collected occurrences. |
| `buger run -- <command>` | Run a command, stream stdout/stderr, capture errors live, and preserve exit code. |
| `buger sources add <path>` | Register a log file for background monitoring (`--project`, `--from-end`). |
| `buger sources list` | List currently enabled monitored log sources. |
| `buger sources remove <path>` | Disable monitoring for a log file. |

### Examples

View recurring error groups with pagination and filtering:

```powershell
buger table --limit 20 --page 1
buger table --project Project-A --status open --severity CRITICAL
```

Example output:

```text
ID | TYPE         | MESSAGE                   | PROJECT   | MODULE      | FIRST SEEN (UTC) | LAST SEEN (UTC)  | COUNT | STATUS
---+--------------+---------------------------+-----------+-------------+------------------+------------------+-------+-------
2  | ValueError   | invalid port <num>        | Beta      | main.py     | 2026-06-01 09:05 | 2026-06-01 09:05 | 1     | open
1  | TypeError    | bad arg <num> for func... | Alpha     | auth.py     | 2026-06-01 09:00 | 2026-06-01 09:01 | 2     | open
```

Monitor a long-running process in real time:

```powershell
buger run --project MyService --unbuffered -- python worker.py --port 8080
```

Watch newly arriving errors live:

```powershell
buger watch --interval 0.5 --tail 5 --project MyService
```

Register an application log file for background monitoring:

```powershell
buger sources add ./logs/app.log --project MyService
buger
```

---

## Python Application Integration

```python
import logging
from buger.config.settings import BugerSettings
from buger.core.collector import ErrorCollector
from buger.integrations.python_exceptions import install_exception_hook
from buger.integrations.python_logging import install_logging_handler

settings = BugerSettings.load()
collector = ErrorCollector(settings)
collector.start()

install_logging_handler(collector, project="MyApp", level=logging.ERROR)
install_exception_hook(collector, project="MyApp")

logger = logging.getLogger("myapp")
try:
    1 / 0
except ZeroDivisionError:
    logger.exception("Calculation failed for request %s", 42)

collector.flush()
collector.stop()
```

---

## Architecture

```text
buger/
├── __init__.py
├── __main__.py
├── cli/
│   ├── main.py              # argparse entry point
│   └── commands.py          # terminal presentation & command handlers (no raw SQL)
├── core/
│   ├── models.py            # ErrorRecord, ErrorGroup, ErrorOccurrence, MonitoredSource
│   ├── normalizer.py        # volatile token normalization (numbers, UUIDs, hex, IPs, timestamps)
│   ├── fingerprint.py       # deterministic SHA-256 group fingerprinting
│   ├── parser.py            # exception, traceback text, log line & streaming parsers
│   ├── collector.py         # bounded queue, writer thread, isolated internal diagnostics
│   └── monitor.py           # background polling coordinator
├── database/
│   ├── connection.py        # WAL mode, foreign keys, integrity checks, transactions
│   ├── schema.py            # tables, constraints, and SQLite indexes
│   └── repository.py        # parameterized SQL repository layer
├── integrations/
│   ├── python_logging.py    # BugerLoggingHandler
│   ├── python_exceptions.py # sys.excepthook & threading.excepthook installers
│   ├── subprocess_monitor.py# live streaming stdout/stderr subprocess monitor
│   └── file_monitor.py      # offset-persisted log tailer with rotation/truncation detection
├── service/
│   ├── lifecycle.py         # OS process lock, PID file management, stale state recovery
│   └── daemon.py            # cross-platform detached daemon & graceful shutdown
├── config/
│   └── settings.py          # per-user app-data directory & environment overrides
└── tests/                   # unit, CLI, lifecycle, and end-to-end test suite
```

---

## Running Tests

Run the full test suite (unit tests, Windows daemon lifecycle tests, CLI tests, and offline package E2E tests):

```powershell
python -m unittest discover -s buger/tests -v
```

---

## License

See repository settings for license information.
