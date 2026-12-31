"""Read the current user's Cority My Tasks page without modifying tasks."""
import argparse
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".local" / "safety" / "tasks.json"
PROFILE = ROOT / ".local" / "safety" / "edge-profile"
URL = "https://emerson.my.cority.com/#/mytasks?actab=0"
RANGE = re.compile(r"^\s*(\d+)\s*[–-]\s*(\d+)\s+of\s+([\d,]+)\s*$|^\s*0\s+of\s+0\s*$")


def load_state(path=STATE):
    if not path.exists():
        return None
    with path.open(encoding="utf-8") as f:
        state = json.load(f)
    if not isinstance(state, dict):
        raise ValueError("Invalid Cority state")
    snapshot = state.get("snapshot")
    if snapshot is not None:
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("at"), str):
            raise ValueError("Invalid Cority snapshot")
        datetime.fromisoformat(snapshot["at"])
        for key in ("incomplete", "complete"):
            records = snapshot.get(key)
            if not isinstance(records, list) or any(
                not isinstance(item, list) or not item or
                any(not isinstance(line, str) or not line for line in item)
                for item in records
            ):
                raise ValueError("Invalid Cority task list")
    attempt = state.get("last_attempt")
    if attempt is not None and (not isinstance(attempt, dict) or not isinstance(attempt.get("ok"), bool)):
        raise ValueError("Invalid Cority sync status")
    return state


def save_state(state, path=STATE):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as out:
            temp = Path(out.name)
            json.dump(state, out, ensure_ascii=False)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def record_failure(reason):
    state = load_state() or {}
    state["last_attempt"] = {"at": datetime.now().astimezone().isoformat(), "ok": False, "error": reason}
    save_state(state)


def parse_range(text):
    match = RANGE.fullmatch(text)
    if not match:
        raise ValueError("Unrecognized Cority pagination")
    if match.group(1) is None:
        return 0, 0, 0
    start, end, total = int(match.group(1)), int(match.group(2)), int(match.group(3).replace(",", ""))
    if not (1 <= start <= end <= total):
        raise ValueError("Invalid Cority pagination")
    return start, end, total


def read_tab(page, name):
    page.get_by_role("tab", name=name, exact=True).click()
    page.wait_for_load_state("networkidle", timeout=30000)
    panel = page.get_by_role("tabpanel", name=name, exact=True)
    range_label = panel.locator(".mat-mdc-paginator-range-label")
    range_label.wait_for(timeout=30000)
    records = []
    expected_start = 1
    total = None
    while True:
        text = range_label.inner_text()
        start, end, current_total = parse_range(text)
        if total is not None and current_total != total:
            raise ValueError("Cority task count changed during collection")
        total = current_total
        if total == 0:
            if panel.locator("li button").count():
                raise ValueError("Cority empty count disagrees with list")
            return records
        if start != expected_start:
            raise ValueError("Cority pages are not consecutive")
        buttons = panel.locator("li button")
        if buttons.count() != end - start + 1:
            raise ValueError("Cority page count disagrees with list")
        for button in buttons.all():
            lines = [line.strip() for line in button.inner_text().splitlines() if line.strip()]
            if not lines:
                raise ValueError("Cority task has no description")
            records.append(lines)
        if end == total:
            return records
        next_button = panel.get_by_role("button", name="Next Page")
        if next_button.is_disabled():
            raise ValueError("Cority next page is unavailable")
        next_button.click()
        page.wait_for_function(
            """({id, previous}) => {
                const panel = document.getElementById(id);
                const label = panel && panel.querySelector('.mat-mdc-paginator-range-label');
                return label && label.textContent.trim() !== previous.trim();
            }""",
            arg={"id": panel.get_attribute("id"), "previous": text}, timeout=30000,
        )
        page.wait_for_load_state("networkidle", timeout=30000)
        expected_start = end + 1


def wait_for_tasks(page, interactive):
    deadline = time.monotonic() + (180 if interactive else 45)
    sso_clicked = False
    while time.monotonic() < deadline:
        if page.get_by_role("tab", name="Incomplete", exact=True).count():
            return
        host = urlparse(page.url).hostname
        if not sso_clicked and host == "emerson.my.cority.com":
            sso = page.get_by_role("button", name="Login with SSO", exact=True)
            if sso.count() and sso.is_visible():
                sso.click(timeout=10000)
                sso_clicked = True
        if not interactive and host == "emerson.okta.com":
            email = page.get_by_role("textbox", name="Email Address", exact=True)
            if email.count() and email.is_visible():
                raise ValueError("Cority SSO requires manual sign-in")
        page.wait_for_timeout(1000)
    raise ValueError("Cority sign-in required or My Tasks did not load")


def collect(interactive):
    from playwright.sync_api import sync_playwright

    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            str(PROFILE), channel="msedge", headless=not interactive,
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            if interactive:
                print("If prompted, complete Cority SSO in the Edge window.", flush=True)
            wait_for_tasks(page, interactive)
            incomplete = read_tab(page, "Incomplete")
            complete = read_tab(page, "Complete")
            return {"at": datetime.now().astimezone().isoformat(),
                    "incomplete": incomplete, "complete": complete}
        finally:
            context.close()


def main():
    from playwright.sync_api import Error as PlaywrightError

    parser = argparse.ArgumentParser()
    parser.add_argument("--interactive", action="store_true")
    args = parser.parse_args()
    try:
        state = load_state() or {}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Cority state cannot be read: {exc}", file=sys.stderr)
        return 1
    try:
        snapshot = collect(args.interactive)
        state = {"snapshot": snapshot, "last_attempt": {"at": snapshot["at"], "ok": True}}
        save_state(state)
        print(json.dumps({"errors": 0, "incomplete": len(snapshot["incomplete"]),
                          "complete": len(snapshot["complete"])}))
        return 0
    except (OSError, ValueError, PlaywrightError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else f"Browser or storage error ({type(exc).__name__})"
        state["last_attempt"] = {"at": datetime.now().astimezone().isoformat(), "ok": False, "error": reason}
        try:
            save_state(state)
        except OSError as write_error:
            print(f"Could not save Cority failure status: {write_error}", file=sys.stderr)
        print(f"Cority sync failed: {reason}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
