"""Daily refresh: start local PostgreSQL if needed, run every collector, regenerate the report.

Usage: python main.py [--skip-fetch] [--open | --no-open]
  --skip-fetch = Excel sources only, no APEX browser fetch
  --open       = open the existing dashboard before refreshing (default)
  --no-open    = do not open the dashboard
"""
import argparse
import errno
import json
import os
import subprocess
import sys
import tempfile
import time
import webbrowser
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IS_WIN = sys.platform == "win32"
PORT = "55432"
EXE = ".exe" if IS_WIN else ""

if IS_WIN:
    BIN = ROOT / ".local" / "pgwin" / "pgsql" / "bin"
    DATA = ROOT / ".local" / "pgdata-win"
else:
    BIN = ROOT / ".local" / "postgresql" / "bin"
    DATA = ROOT / ".local" / "postgresql" / "data"

LOG_DIR = ROOT / ".local" / "logs"
LOG_FILE = LOG_DIR / f"run-{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}.log"


def log(msg):
    line = f"{datetime.now():%H:%M:%S} {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


@contextmanager
def refresh_lock():
    with (LOG_DIR / "refresh.lock").open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        try:
            if IS_WIN:
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
            return
        yield True


def pg_ready():
    try:
        r = subprocess.run([str(BIN / f"pg_isready{EXE}"), "-h", "127.0.0.1", "-p", PORT],
                           capture_output=True)
    except FileNotFoundError:
        return False
    return r.returncode == 0


def ensure_postgres():
    if pg_ready():
        return True
    startup_log = LOG_DIR / "postgres-startup.log"
    log(f"starting PostgreSQL (details: {startup_log})")
    try:
        with startup_log.open("ab") as output:
            if IS_WIN:
                subprocess.Popen([str(BIN / "postgres.exe"), "-D", str(DATA), "-p", PORT],
                                 stdout=output, stderr=subprocess.STDOUT,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                result = subprocess.run([str(BIN / "pg_ctl"), "-D", str(DATA),
                                         "-l", str(DATA.parent / "server.log"),
                                         "-w", "-t", "60", "start"],
                                        stdout=output, stderr=subprocess.STDOUT)
                if result.returncode:
                    log(f"pg_ctl exited with code {result.returncode}")
    except OSError as exc:
        log(f"PostgreSQL startup failed: {exc}")
        return False
    for _ in range(30):
        if pg_ready():
            return True
        time.sleep(2)
    return False


def edge_browser():
    """Path to msedge.exe from the App Paths registration (Windows), or None."""
    import winreg
    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key) as k:
                exe = winreg.QueryValue(k, None)
        except OSError:
            continue
        if exe and Path(exe).is_file():
            return exe
    return None


def open_dashboard(dashboard: Path):
    if not IS_WIN:
        if not webbrowser.open_new(dashboard.as_uri()):
            raise OSError("No browser could open the dashboard")
        return
    # always Edge, in its own window: a plain startfile only adds a tab to an existing (often hidden) window
    exe = edge_browser()
    if exe:
        try:
            subprocess.Popen([exe, "--new-window", dashboard.as_uri()])
            return
        except OSError as exc:
            log(f"Edge could not be started: {exc}; using the default application")
    else:
        log("Edge not found; using the default application")
    os.startfile(str(dashboard))


def write_refresh_status(status):
    directory = ROOT / ".local" / "reports"
    directory.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"channel": "csc-refresh-status", **status}, ensure_ascii=True).replace("<", "\\u003c")
    document = f"<!doctype html><meta charset='utf-8'><script>parent.postMessage({payload}, '*');</script>"
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                         suffix=".tmp", delete=False) as out:
            temp = Path(out.name)
            out.write(document)
        temp.replace(directory / "refresh-status.html")
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def step_error(name, result):
    if result.returncode:
        return f"exit code {result.returncode}"
    if name == "report":
        return None
    for line in reversed(result.stdout.splitlines()):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        errors = data.get("errors")
        if isinstance(errors, int) and not isinstance(errors, bool):
            return f"{errors} record errors" if errors > 0 else None if errors == 0 else "invalid error count"
        if name == "mail_sync" and isinstance(data.get("marked_sent"), int):
            return None
        if isinstance(data.get("skipped"), str) and data["skipped"]:
            return None
        break
    return "missing or invalid collector result"


def safety_sync_due(now):
    """Only collect on Monday, until one complete snapshot has been saved that day."""
    if now.weekday() != 0:
        return False
    from scripts.collect_safety import load_state
    try:
        state = load_state(ROOT / ".local" / "safety" / "tasks.json") or {}
        snapshot = state.get("snapshot")
        if not snapshot:
            return True
        recorded = datetime.fromisoformat(snapshot["at"])
        if recorded.tzinfo is None or recorded.utcoffset() is None or recorded > now:
            raise ValueError("invalid Cority snapshot timestamp")
        return recorded.astimezone(now.tzinfo).date() != now.date()
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        log(f"Cannot determine the last successful safety sync: {exc}")
        return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-fetch", action="store_true",
                    help="Excel sources only, no APEX browser fetch")
    open_group = ap.add_mutually_exclusive_group()
    open_group.add_argument("--open", dest="open", action="store_true", default=True,
                            help="open the dashboard when done (default)")
    open_group.add_argument("--no-open", dest="open", action="store_false",
                            help="do not open the dashboard")
    args = ap.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with refresh_lock() as acquired:
        if not acquired:
            log("Refresh already running; this run will not start")
            return 1
        return run_refresh(args)


def run_refresh(args):
    dashboard = ROOT / ".local" / "reports" / "dashboard.html"
    status = {"id": LOG_FILE.stem, "state": "running",
              "started": datetime.now().astimezone().isoformat(),
              "finished": None, "failed": [], "generated": False}
    try:
        write_refresh_status(status)
    except OSError as exc:
        log(f"Cannot publish refresh status: {exc}")
        return 1
    opened = False
    open_failed = False
    trigger = "manual" if os.environ.get("CSC_TRIGGER") == "manual" else "scheduled"
    log(f"start: trigger={trigger} args={' '.join(sys.argv[1:])}")
    try:
        if args.open and dashboard.is_file():
            try:
                open_dashboard(dashboard)
                opened = True
            except OSError as exc:
                log(f"Could not open dashboard: {exc}")
                open_failed = True

        if not ensure_postgres():
            log("PostgreSQL did not start")
            status.update(state="failed", failed=["PostgreSQL"])
            return 1

        steps = []
        if not args.skip_fetch:
            steps += [("customer_apex", ["scripts/collect_customer_apex.py", "--fetch"]),
                      ("internal_apex", ["scripts/collect_internal_apex.py", "--fetch"]),
                      ("onsite_so", ["scripts/collect_onsite_so.py", "--fetch"])]
            interactive_safety = os.environ.get("CSC_TRIGGER") == "manual" or (
                "CSC_TRIGGER" not in os.environ and args.open)
            safety_cmd = ["scripts/collect_safety.py"] + (["--interactive"] if interactive_safety else [])
            steps.append(("safety", safety_cmd))
        steps += [("standards", ["scripts/collect_standards.py"]),
                  ("matrix", ["scripts/collect_matrix.py"]),
                  ("onsite", ["scripts/collect_onsite.py"]),
                  ("onsite_check", ["scripts/check_onsite.py"]),
                  ("qing_so_check", ["scripts/check_qing_so.py"]),
                  ("mail_sync", ["scripts/onsite_mail.py", "--sync"]),
                  ("report", ["scripts/report.py"])]

        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "CSC_REFRESH_RUN_ID": status["id"]}
        failed = []
        for name, cmd in steps:
            if name == "safety" and not safety_sync_due(datetime.now().astimezone()):
                log("SKIPPED: safety; not Monday or already synced this Monday")
                continue
            if name == "report" and failed:
                log("SKIPPED: report; keeping the previous dashboard after refresh errors")
                break
            log(f"== {name}")
            r = subprocess.run([sys.executable, *cmd], cwd=ROOT, env=env, capture_output=True,
                               text=True, encoding="utf-8", errors="replace")
            out = (r.stdout + r.stderr).strip()
            if out:
                with LOG_FILE.open("a", encoding="utf-8") as f:
                    f.write(out + "\n")
            error = step_error(name, r)
            if name == "report" and error is None:
                try:
                    if f'data-refresh-run="{status["id"]}"' not in dashboard.read_text(encoding="utf-8"):
                        error = "generated dashboard does not match this refresh"
                except OSError as exc:
                    error = f"cannot read generated dashboard: {exc}"
            if error:
                if name == "safety":
                    log(f"WARNING: {name}: {error}; calibration refresh continues")
                    try:
                        from scripts.collect_safety import record_failure
                        record_failure(error)
                    except (OSError, ValueError, json.JSONDecodeError) as exc:
                        log(f"Could not record safety failure status: {exc}")
                else:
                    failed.append(name)
                    log(f"FAILED: {name}: {error}")
            else:
                log(f"ok: {name}")
                if name == "report":
                    status["generated"] = True
        log(f"done, failed steps: {len(failed)}")
        status["failed"] = failed
        status["state"] = "failed" if failed else "partial" if args.skip_fetch else "success"
        if args.open and not opened and not open_failed:
            if not dashboard.is_file():
                log(f"Dashboard not found: {dashboard}")
                return max(len(failed), 1)
            try:
                open_dashboard(dashboard)
            except OSError as exc:
                log(f"Could not open dashboard: {exc}")
                open_failed = True
        return max(len(failed), int(open_failed))
    finally:
        if status["state"] == "running":
            status.update(state="failed", failed=["refresh interrupted"])
            log("Refresh interrupted; the previous dashboard may be outdated")
        status["finished"] = datetime.now().astimezone().isoformat()
        try:
            write_refresh_status(status)
        except OSError as exc:
            log(f"Cannot publish refresh status: {exc}")
            raise


if __name__ == "__main__":
    sys.exit(main())
