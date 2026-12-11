"""End-to-end integration tests: packaging, cross-CWD global CLI, terminal survival, and multi-project reliability."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest
import venv

from buger.config.settings import BugerSettings
from buger.database.connection import initialize_database
from buger.database.repository import ErrorRepository
from buger.service.daemon import stop_background_collector
from buger.service.lifecycle import get_service_status, is_process_alive

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class TestEndToEndWorkflow(unittest.TestCase):
    def test_offline_package_install_global_cli_and_terminal_survival(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            venv_dir = tmp_path / "venv"
            data_dir = tmp_path / "buger_data"
            dir_a = tmp_path / "workspace_a"
            dir_b = tmp_path / "workspace_b"
            dir_a.mkdir()
            dir_b.mkdir()

            # Build isolated venv with bundled pip and install Buger offline
            venv.create(venv_dir, with_pip=True)
            scripts_dir = Path(
                sysconfig.get_path(
                    "scripts",
                    vars={"base": str(venv_dir), "platbase": str(venv_dir)},
                )
            )
            venv_python = scripts_dir / ("python.exe" if os.name == "nt" else "python")

            install_proc = subprocess.run(
                [
                    str(venv_python),
                    "-m",
                    "pip",
                    "install",
                    "--no-build-isolation",
                    "--no-index",
                    "--no-deps",
                    str(PROJECT_ROOT),
                ],
                cwd=str(tmp_path),
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                install_proc.returncode,
                0,
                f"pip install failed:\nSTDOUT:\n{install_proc.stdout}\nSTDERR:\n{install_proc.stderr}",
            )

            buger_exe = scripts_dir / ("buger.exe" if os.name == "nt" else "buger")
            self.assertTrue(buger_exe.exists(), f"Missing console script: {buger_exe}")

            env = os.environ.copy()
            env["BUGER_DATA_DIR"] = str(data_dir)
            env.pop("BUGER_DB_PATH", None)
            settings = BugerSettings.load(data_dir=data_dir)

            try:
                # 1. Start collector from dir_a; calling process exits immediately
                start_proc = subprocess.run(
                    [str(buger_exe)],
                    cwd=str(dir_a),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(start_proc.returncode, 0, start_proc.stderr)
                self.assertIn("started (PID", start_proc.stdout)

                # Collector must remain alive after starter process terminated
                svc_status = get_service_status(settings, clean_stale=False)
                self.assertTrue(svc_status.running)
                self.assertIsNotNone(svc_status.pid)
                assert svc_status.pid is not None
                self.assertTrue(is_process_alive(svc_status.pid))

                # 2. Repeated startup from dir_b (also verifying Buger alias on Windows/case-insensitive or script)
                alias_exe = scripts_dir / ("Buger.exe" if os.name == "nt" else "Buger")
                dup_proc = subprocess.run(
                    [str(alias_exe)],
                    cwd=str(dir_b),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(dup_proc.returncode, 0, dup_proc.stderr)
                self.assertIn("already running", dup_proc.stdout)
                self.assertIn(str(svc_status.pid), dup_proc.stdout)

                # 3. Register a log file for Project-Logs from dir_a and write recurring errors
                log_file = dir_a / "service.log"
                log_file.write_text("2026-06-01 09:00:00 INFO ready\n", encoding="utf-8")
                add_src = subprocess.run(
                    [str(buger_exe), "sources", "add", str(log_file), "--project", "Project-Logs"],
                    cwd=str(dir_a),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(add_src.returncode, 0, add_src.stderr)

                with open(log_file, "a", encoding="utf-8") as fh:
                    fh.write("2026-06-01 09:01:00 ERROR Timeout on node 1\n")
                    fh.write("2026-06-01 09:02:00 ERROR Timeout on node 2\n")

                # Wait for background daemon to ingest log errors
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    conn = initialize_database(settings.db_path)
                    try:
                        cnt = ErrorRepository(conn).get_database_stats().total_occurrences
                    finally:
                        conn.close()
                    if cnt >= 2:
                        break
                    time.sleep(0.1)

                # 4. Run monitored subprocess from dir_b for Project-CLI
                run_proc = subprocess.run(
                    [
                        str(buger_exe),
                        "run",
                        "--project",
                        "Project-CLI",
                        "--",
                        str(venv_python),
                        "-c",
                        "import sys; print('CRITICAL: fatal crash 7', file=sys.stderr); sys.exit(7)",
                    ],
                    cwd=str(dir_b),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(run_proc.returncode, 7)

                # 5. Run a Python app using Buger's installed logging + excepthook integrations for Project-App
                py_app = subprocess.run(
                    [
                        str(venv_python),
                        "-c",
                        (
                            "import logging\n"
                            "from buger.config.settings import BugerSettings\n"
                            "from buger.core.collector import ErrorCollector\n"
                            "from buger.integrations.python_logging import install_logging_handler\n"
                            "from buger.integrations.python_exceptions import install_exception_hook\n"
                            "c = ErrorCollector(BugerSettings.load())\n"
                            "install_logging_handler(c, project='Project-App', async_mode=False)\n"
                            "install_exception_hook(c, project='Project-App')\n"
                            "logging.getLogger('app').error('Cache miss key 99')\n"
                            "raise ValueError('bad payload 5')\n"
                        ),
                    ],
                    cwd=str(dir_a),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(py_app.returncode, 0)

                # 6. Verify `buger table` and `buger status` from dir_b show all 3 projects
                table_proc = subprocess.run(
                    [str(buger_exe), "table", "--limit", "10"],
                    cwd=str(dir_b),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(table_proc.returncode, 0, table_proc.stderr)
                table_out = table_proc.stdout
                self.assertIn("Project-Logs", table_out)
                self.assertIn("Project-CLI", table_out)
                self.assertIn("Project-App", table_out)
                self.assertIn("ValueError", table_out)

                status_proc = subprocess.run(
                    [str(buger_exe), "status"],
                    cwd=str(dir_b),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(status_proc.returncode, 0, status_proc.stderr)
                self.assertIn("Collector status : running", status_proc.stdout)
                self.assertIn("Projects         : 3", status_proc.stdout)

                # 7. Stop collector, restart, and verify DB persistence across restarts
                stop_proc = subprocess.run(
                    [str(buger_exe), "stop"],
                    cwd=str(dir_b),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(stop_proc.returncode, 0, stop_proc.stderr)
                self.assertIn("stopped gracefully", stop_proc.stdout)
                self.assertFalse(is_process_alive(svc_status.pid))

                restart_proc = subprocess.run(
                    [str(buger_exe)],
                    cwd=str(dir_a),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(restart_proc.returncode, 0, restart_proc.stderr)
                self.assertIn("started (PID", restart_proc.stdout)

                table_after = subprocess.run(
                    [str(buger_exe), "table"],
                    cwd=str(dir_a),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(table_after.returncode, 0)
                self.assertIn("Project-Logs", table_after.stdout)
                self.assertIn("Project-App", table_after.stdout)
            finally:
                stop_background_collector(settings, timeout=5.0)


if __name__ == "__main__":
    unittest.main()
