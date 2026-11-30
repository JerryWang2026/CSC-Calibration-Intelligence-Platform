"""Preflight: verify the runtime environment before any collector runs.

Usage: python scripts/preflight.py   (exit code 0 = all required checks passed)
"""
import os
import shutil
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ONEDRIVE_CANDIDATES = [
    Path.home() / "OneDrive - Emerson",
    Path.home() / "OneDrive",
]
BORROW_REL = Path("00 General - TM-CSC Calibration team") / "01 BorrowList&Standards list 2026.xlsx"
CERT_REL = Path("01 Calibration Standard Reports of Calibration")


def load_env(path: Path) -> None:
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def find(rel: Path, override_env: str):
    if os.environ.get(override_env):
        p = Path(os.environ[override_env])
        return p if p.exists() else None
    for base in ONEDRIVE_CANDIDATES:
        if (base / rel).exists():
            return base / rel
    return None


def edge_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch(channel="msedge", headless=True).close()
        return True
    except Exception:
        return False


def port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def main() -> int:
    load_env(ROOT / ".env")
    checks = []

    def check(name, ok, detail="", required=True):
        checks.append((name, ok, required))
        print(f"[{'OK' if ok else ('FAIL' if required else 'WARN')}] {name}" + (f" - {detail}" if detail else ""))

    check("Python >= 3.10", sys.version_info >= (3, 10), sys.version.split()[0])
    try:
        import playwright  # noqa: F401
        check("playwright installed", True)
    except ImportError:
        check("playwright installed", False, "pip install playwright")
    for mod in ("openpyxl", "pandas"):
        try:
            __import__(mod)
            check(f"{mod} installed", True)
        except ImportError:
            check(f"{mod} installed", False, f"pip install {mod}")
    check("Edge launchable via Playwright", edge_available())
    check("APEX_USER/APEX_PASS set", bool(os.environ.get("APEX_USER") and os.environ.get("APEX_PASS")), "in ignored .env")
    borrow = find(BORROW_REL, "BORROW_LIST_PATH")
    check("Borrow List / Standards List file", borrow is not None, str(borrow or "set BORROW_LIST_PATH"))
    certs = find(CERT_REL, "CERT_ROOT")
    check("Certificate root folder", certs is not None, str(certs or "set CERT_ROOT"))
    host, port = os.environ.get("PGHOST", "127.0.0.1"), int(os.environ.get("PGPORT", "55432"))
    check("Local PostgreSQL reachable", port_open(host, port), f"{host}:{port} (bash scripts/db.sh setup)", required=False)

    failed = [n for n, ok, req in checks if req and not ok]
    print("Preflight passed." if not failed else f"Preflight failed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
