"""Interactive NI calibration-site session (ni.com/calibration -> sine.ni.com).

Opens a visible Edge window with a persistent profile. The human completes the site's
verification once; the script waits for it and never tries to bypass it. After that the
session (cookies) is reused from the profile on later runs.

Usage: python scripts/sine_session.py <out_dir> [--sn SN ...]
Without --sn it only dumps the search page structure.
"""
import argparse
import json
import sys
import time
from pathlib import Path

URL = "https://sine.ni.com/apps/utf8/nical.main"
PROFILE = Path(__file__).resolve().parent.parent / ".local" / "edge-profile"
DEBUG_PORT = 9222
EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def start_edge() -> None:
    """Start a normal (not automation-driven) Edge the user can verify in, with a debug port to attach to later."""
    import os
    import socket
    import subprocess

    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", DEBUG_PORT)) == 0:
            return
    exe = next(p for p in EDGE_PATHS if os.path.exists(p))
    subprocess.Popen([exe, f"--remote-debugging-port={DEBUG_PORT}", f"--user-data-dir={PROFILE}", URL])
    time.sleep(4)


def verified(page) -> bool:
    try:
        text = page.inner_text("body").lower()
    except Exception:
        return False
    return (
        "just a moment" not in page.title().lower()
        and "security verification" not in text
        and "cloudflare" not in text
        and page.locator("[name='cf-turnstile-response']").count() == 0
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir")
    ap.add_argument("--sn", nargs="*", default=[])
    ap.add_argument("--wait-seconds", type=int, default=300)
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        start_edge()
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{DEBUG_PORT}")
        ctx = browser.contexts[0]
        page = next((pg for pg in ctx.pages if "sine.ni.com" in pg.url), None) or ctx.new_page()
        if "sine.ni.com" not in page.url:
            page.goto(URL, wait_until="load")
        print("If a verification appears, complete it in the Edge window...")
        deadline = time.time() + args.wait_seconds
        while not verified(page):
            if time.time() > deadline:
                print("Timed out waiting for verification", file=sys.stderr)
                return 3
            page.wait_for_timeout(2000)
        page.wait_for_timeout(2000)
        page.screenshot(path=str(out / "search.png"), full_page=True)
        info = {
            "url": page.url,
            "title": page.title(),
            "controls": page.eval_on_selector_all(
                "input,select,button,textarea,form",
                "es => es.map(e => ({tag:e.tagName, name:e.name, id:e.id, type:e.type, action:e.action||'', text:(e.innerText||e.value||'').slice(0,60)}))",
            ),
            "text": page.inner_text("body")[:1500],
        }
        (out / "search_structure.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[OK] verified; wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
