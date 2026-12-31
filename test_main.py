import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import main


def successful_step(command, **kwargs):
    name = Path(command[1]).stem
    if name == "report":
        dashboard = Path(kwargs["cwd"]) / ".local" / "reports" / "dashboard.html"
        dashboard.parent.mkdir(parents=True, exist_ok=True)
        dashboard.write_text(f'<main data-refresh-run="{kwargs["env"]["CSC_REFRESH_RUN_ID"]}">', encoding="utf-8")
    output = '{"marked_sent": 0}' if name == "onsite_mail" else '{"errors": 0}'
    return subprocess.CompletedProcess(command, 0, output, "")


def read_status(root):
    text = (root / ".local" / "reports" / "refresh-status.html").read_text(encoding="utf-8")
    return json.loads(text.split("parent.postMessage(", 1)[1].split(", '*');", 1)[0])


class DashboardOpeningTests(unittest.TestCase):
    def test_dashboard_opening_options(self):
        for arguments, should_open in (([], True), (["--open"], True), (["--no-open"], False)):
            with self.subTest(arguments=arguments), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                dashboard = root / ".local" / "reports" / "dashboard.html"
                dashboard.parent.mkdir(parents=True)
                dashboard.write_text("dashboard", encoding="utf-8")
                with patch.object(main, "ROOT", root), \
                     patch.object(main, "LOG_DIR", root), \
                     patch.object(main, "LOG_FILE", root / "run.log"), \
                     patch.object(main, "IS_WIN", True), \
                     patch.object(main, "ensure_postgres", return_value=True), \
                     patch.object(main.subprocess, "run", side_effect=successful_step), \
                     patch.object(main, "open_dashboard") as open_dashboard, \
                     patch("sys.argv", ["main.py", *arguments]):
                    self.assertEqual(main.main(), 0)
                    if should_open:
                        open_dashboard.assert_called_once_with(dashboard)
                    else:
                        open_dashboard.assert_not_called()

    def test_open_dashboard_uses_new_browser_window(self):
        dashboard = Path(tempfile.gettempdir()) / "dashboard.html"
        with patch.object(main, "IS_WIN", True), \
             patch.object(main, "edge_browser", return_value=r"C:\Edge\msedge.exe"), \
             patch.object(main.subprocess, "Popen") as popen, \
             patch.object(main.os, "startfile", create=True) as startfile:
            main.open_dashboard(dashboard)
        popen.assert_called_once_with([r"C:\Edge\msedge.exe", "--new-window", dashboard.as_uri()])
        startfile.assert_not_called()

    def test_open_dashboard_falls_back_to_startfile(self):
        dashboard = Path(tempfile.gettempdir()) / "dashboard.html"
        with patch.object(main, "IS_WIN", True), \
             patch.object(main, "edge_browser", return_value=None), \
             patch.object(main, "log") as log, \
             patch.object(main.subprocess, "Popen") as popen, \
             patch.object(main.os, "startfile", create=True) as startfile:
            main.open_dashboard(dashboard)
        popen.assert_not_called()
        log.assert_called_once()
        startfile.assert_called_once_with(str(dashboard))

    def test_edge_failure_is_logged_before_fallback(self):
        dashboard = Path(tempfile.gettempdir()) / "dashboard.html"
        with patch.object(main, "IS_WIN", True), \
             patch.object(main, "edge_browser", return_value=r"C:\Edge\msedge.exe"), \
             patch.object(main.subprocess, "Popen", side_effect=OSError("launch failed")), \
             patch.object(main, "log") as log, \
             patch.object(main.os, "startfile", create=True) as startfile:
            main.open_dashboard(dashboard)
        self.assertIn("launch failed", log.call_args.args[0])
        startfile.assert_called_once_with(str(dashboard))

    def test_failed_report_warns_and_opens_existing_dashboard(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            dashboard = root / ".local" / "reports" / "dashboard.html"
            dashboard.parent.mkdir(parents=True)
            dashboard.write_text("old dashboard", encoding="utf-8")

            def run_step(command, **kwargs):
                if command[1].endswith("report.py"):
                    return subprocess.CompletedProcess(command, 1, "", "report failed")
                return successful_step(command, **kwargs)

            with patch.object(main, "ROOT", root), \
                 patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "ensure_postgres", return_value=True), \
                 patch.object(main.subprocess, "run", side_effect=run_step), \
                 patch.object(main, "open_dashboard") as open_dashboard, \
                 patch("sys.argv", ["main.py"]):
                self.assertEqual(main.main(), 1)
            open_dashboard.assert_called_once_with(dashboard)
            self.assertEqual(dashboard.read_text(encoding="utf-8"), "old dashboard")
            self.assertEqual(read_status(root)["state"], "failed")
            self.assertEqual(read_status(root)["failed"], ["report"])

    def test_dashboard_open_failure_returns_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            dashboard = root / ".local" / "reports" / "dashboard.html"
            dashboard.parent.mkdir(parents=True)
            dashboard.write_text("dashboard", encoding="utf-8")
            with patch.object(main, "ROOT", root), \
                 patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "ensure_postgres", return_value=True), \
                 patch.object(main.subprocess, "run", side_effect=successful_step), \
                 patch.object(main, "open_dashboard", side_effect=OSError("cannot open")), \
                 patch("sys.argv", ["main.py"]):
                self.assertEqual(main.main(), 1)
            self.assertIn("Could not open dashboard: cannot open", (root / "run.log").read_text(encoding="utf-8"))

    def test_existing_dashboard_opens_before_refresh_and_records_success(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            dashboard = root / ".local" / "reports" / "dashboard.html"
            dashboard.parent.mkdir(parents=True)
            dashboard.write_text("old", encoding="utf-8")
            events = []

            def open_first(path):
                events.append("open")
                self.assertEqual(read_status(root)["state"], "running")

            def run_step(command, **kwargs):
                events.append(Path(command[1]).stem)
                return successful_step(command, **kwargs)

            with patch.object(main, "ROOT", root), patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "ensure_postgres", return_value=True), \
                 patch.object(main.subprocess, "run", side_effect=run_step), \
                 patch.object(main, "open_dashboard", side_effect=open_first), \
                 patch("sys.argv", ["main.py"]):
                self.assertEqual(main.main(), 0)
            self.assertEqual(events[0:2], ["open", "collect_customer_apex"])
            self.assertEqual(read_status(root)["state"], "success")
            self.assertTrue(read_status(root)["generated"])

    def test_record_errors_keep_old_dashboard_and_signal_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            dashboard = root / ".local" / "reports" / "dashboard.html"
            dashboard.parent.mkdir(parents=True)
            dashboard.write_text("old dashboard", encoding="utf-8")
            called = []

            def run_step(command, **kwargs):
                name = Path(command[1]).stem
                called.append(name)
                if name == "collect_customer_apex":
                    return subprocess.CompletedProcess(command, 0, '{"errors": 2}', "")
                return successful_step(command, **kwargs)

            with patch.object(main, "ROOT", root), patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "ensure_postgres", return_value=True), \
                 patch.object(main.subprocess, "run", side_effect=run_step), \
                 patch.object(main, "open_dashboard"), patch("sys.argv", ["main.py"]):
                self.assertEqual(main.main(), 1)
            self.assertNotIn("report", called)
            self.assertEqual(dashboard.read_text(encoding="utf-8"), "old dashboard")
            self.assertEqual(read_status(root)["failed"], ["customer_apex"])
            self.assertFalse(read_status(root)["generated"])

    def test_skip_fetch_is_marked_partial(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.object(main, "ROOT", root), patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "ensure_postgres", return_value=True), \
                 patch.object(main.subprocess, "run", side_effect=successful_step), \
                 patch("sys.argv", ["main.py", "--skip-fetch", "--no-open"]):
                self.assertEqual(main.main(), 0)
            self.assertEqual(read_status(root)["state"], "partial")

    def test_safety_failure_does_not_block_calibration_report(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            called = []

            def run_step(command, **kwargs):
                name = Path(command[1]).stem
                called.append(name)
                if name == "collect_safety":
                    return subprocess.CompletedProcess(command, 1, "", "sign-in required")
                return successful_step(command, **kwargs)

            with patch.object(main, "ROOT", root), patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "ensure_postgres", return_value=True), \
                 patch.object(main.subprocess, "run", side_effect=run_step), \
                 patch.object(main, "safety_sync_due", return_value=True), \
                 patch("scripts.collect_safety.record_failure") as record_failure, \
                 patch("sys.argv", ["main.py", "--no-open"]):
                self.assertEqual(main.main(), 0)
            self.assertIn("report", called)
            self.assertIn("WARNING: safety", (root / "run.log").read_text(encoding="utf-8"))
            record_failure.assert_called_once_with("exit code 1")

    def test_first_run_opens_after_dashboard_is_created(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            dashboard = root / ".local" / "reports" / "dashboard.html"
            with patch.object(main, "ROOT", root), patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "ensure_postgres", return_value=True), \
                 patch.object(main.subprocess, "run", side_effect=successful_step), \
                 patch.object(main, "open_dashboard") as open_dashboard, \
                 patch("sys.argv", ["main.py"]):
                self.assertEqual(main.main(), 0)
            open_dashboard.assert_called_once_with(dashboard)
            self.assertEqual(read_status(root)["state"], "success")

    def test_missing_collector_result_is_not_success(self):
        result = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        self.assertEqual(main.step_error("customer_apex", result), "missing or invalid collector result")


class RefreshSafetyTests(unittest.TestCase):
    def test_safety_schedule_retries_monday_until_success(self):
        from scripts.collect_safety import save_state

        zone = timezone(timedelta(hours=8))
        monday = datetime(2026, 12, 28, 10, tzinfo=zone)
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(main, "ROOT", Path(temp_dir)):
            path = Path(temp_dir) / ".local" / "safety" / "tasks.json"
            self.assertTrue(main.safety_sync_due(monday))
            self.assertFalse(main.safety_sync_due(monday + timedelta(days=1)))
            save_state({"last_attempt": {"ok": False}}, path)
            self.assertTrue(main.safety_sync_due(monday))
            save_state({"snapshot": {"at": "2026-12-28T01:00:00+00:00",
                                     "incomplete": [], "complete": []},
                        "last_attempt": {"ok": True}}, path)
            self.assertFalse(main.safety_sync_due(monday))
            self.assertFalse(main.safety_sync_due(monday + timedelta(days=1)))
            self.assertFalse(main.safety_sync_due(monday + timedelta(days=6)))
            self.assertTrue(main.safety_sync_due(monday + timedelta(days=7)))

    def test_safety_not_started_on_non_monday_or_after_monday_success(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            calls = []

            def run_step(command, **kwargs):
                calls.append(Path(command[1]).stem)
                return successful_step(command, **kwargs)

            with patch.object(main, "ROOT", root), patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "ensure_postgres", return_value=True), \
                 patch.object(main, "safety_sync_due", return_value=False), \
                 patch.object(main.subprocess, "run", side_effect=run_step), \
                 patch("sys.argv", ["main.py", "--no-open"]):
                self.assertEqual(main.main(), 0)
            self.assertNotIn("collect_safety", calls)
            self.assertIn("SKIPPED: safety", (root / "run.log").read_text(encoding="utf-8"))

    def test_lock_blocks_other_process_and_releases_on_exit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            code = (
                "import sys; from pathlib import Path; import main; "
                "main.LOG_DIR = Path(sys.argv[1]); main.LOG_FILE = main.LOG_DIR / 'run.log'; "
                "main.ensure_postgres = lambda: (_ for _ in ()).throw(AssertionError('started')); "
                "sys.argv = ['main.py', '--no-open']; sys.exit(main.main())"
            )
            with patch.object(main, "LOG_DIR", root), main.refresh_lock() as acquired:
                self.assertTrue(acquired)
                result = subprocess.run(
                    [sys.executable, "-B", "-c", code, str(root)],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("Refresh already running", result.stdout)
            with patch.object(main, "LOG_DIR", root), main.refresh_lock() as acquired:
                self.assertTrue(acquired)

    @unittest.skipUnless(sys.platform == "win32", "Windows PostgreSQL startup")
    def test_postgres_startup_preserves_existing_pid_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            pid = root / "postmaster.pid"
            pid.write_text("existing process", encoding="utf-8")
            with patch.object(main, "DATA", root), \
                 patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "pg_ready", side_effect=[False, True]), \
                 patch.object(main.subprocess, "Popen") as popen:
                self.assertTrue(main.ensure_postgres())
            self.assertEqual(pid.read_text(encoding="utf-8"), "existing process")
            self.assertIsNot(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)

    @unittest.skipUnless(sys.platform == "win32", "Windows PostgreSQL startup")
    def test_postgres_start_failure_is_logged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.object(main, "DATA", root), \
                 patch.object(main, "LOG_DIR", root), \
                 patch.object(main, "LOG_FILE", root / "run.log"), \
                 patch.object(main, "pg_ready", return_value=False), \
                 patch.object(main.subprocess, "Popen", side_effect=OSError("cannot start")):
                self.assertFalse(main.ensure_postgres())
            self.assertIn("PostgreSQL startup failed: cannot start", (root / "run.log").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
