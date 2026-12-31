"""Shared helpers for collectors: env, DB connection, ingestion runs, versions, assets, APEX export."""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGIN_URL = "https://apex.natinst.com/apexp/f?p=NIAPEXMENU:101"
PLACEHOLDERS = {"", "n/a", "na", "none", "null", "-"}


def load_env() -> None:
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    os.environ.setdefault("PGHOST", "127.0.0.1")
    os.environ.setdefault("PGPORT", "55432")
    os.environ.setdefault("PGDATABASE", "csc_calibration")
    os.environ.setdefault("PGUSER", "csc_admin")


def clean(v) -> str:
    s = "" if v is None else str(v).strip()
    return "" if s.lower() in PLACEHOLDERS else s


def sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def fingerprint(path: Path) -> str:
    """Cheap change signal for a file (size + mtime); no file content is read."""
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def copy_open_file(src: Path, dst: Path, attempts: int = 12, wait: float = 10.0) -> None:
    """Copy a workbook that may be locked. Plain open() is denied while Excel holds it (Win32 CopyFile still works);
    OneDrive briefly locks it exclusively while syncing a new version, so retry for a while before giving up."""
    import shutil
    import time
    for i in range(attempts):
        try:
            shutil.copyfile(src, dst)
            return
        except PermissionError as e:
            err = e
            if os.name == "nt":
                import ctypes
                if ctypes.windll.kernel32.CopyFileW(str(src), str(dst), False):
                    return
                err = ctypes.WinError()
        if i < attempts - 1:
            time.sleep(wait)
    raise err


def unchanged_since_last_run(conn, code: str, fp: str) -> bool:
    """True only when the latest run succeeded with the same fingerprint."""
    with conn.cursor() as cur:
        cur.execute("SELECT r.parameters::jsonb->>'fingerprint', r.status FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id "
                    "WHERE s.code = %s ORDER BY r.id DESC LIMIT 1", (code,))
        row = cur.fetchone()
    return bool(row and row[0] == fp and row[1] == "completed")


def onedrive_root() -> Path:
    for k in ("OneDriveCommercial", "OneDrive"):
        if os.environ.get(k):
            return Path(os.environ[k])
    raise RuntimeError("OneDrive folder not found (set OneDriveCommercial)")


def latest_saved_report(labels: list[str], name: str) -> str | None:
    """Newest '<name> YYYY[ ]MMDD' saved report, e.g. 'CSC Calibration 20260312' over '... 2023 1122'; ignores '... all'."""
    best, key = None, ""
    for t in labels:
        if re.fullmatch(rf"(?:\d+\.\s*)?{re.escape(name)}", t.strip(), re.I) and not best:
            best = t  # undated view, e.g. '114. CSC Onsite Open Order'; any dated one still wins
            continue
        m = re.fullmatch(rf"(?:\d+\.\s*)?{re.escape(name)}\s+(\d{{4}})\s*(\d{{4}})?", t.strip(), re.I)
        if m and m.group(1) + (m.group(2) or "0000") >= key:
            best, key = t, m.group(1) + (m.group(2) or "0000")
    return best


def apex_csv(page_url: str, filters: dict | None = None, saved_report: str | None = None) -> str:
    """Log in to APEX (read-only), optionally set page select filters and the newest dated interactive-report
    view named `saved_report`, return the page's CSV export."""
    user, pwd = os.environ.get("APEX_USER"), os.environ.get("APEX_PASS")
    if not user or not pwd:
        raise RuntimeError("APEX_USER / APEX_PASS not set")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, channel="msedge")
        try:
            ctx = browser.new_context()
            ctx.set_default_timeout(180000)
            page = ctx.new_page()
            page.goto(LOGIN_URL, wait_until="domcontentloaded")
            page.get_by_placeholder("username").fill(user)
            page.get_by_placeholder("password").fill(pwd)
            page.get_by_role("button", name="Login").click()
            page.wait_for_load_state("networkidle")
            if page.locator("#P101_PASSWORD").count() > 0:
                raise RuntimeError("APEX login failed")
            session = page.url.split("f?p=")[-1].split(":")[2] if "f?p=" in page.url else ""
            page.goto(f"{page_url}:{session}" if session else page_url, wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle")
            for item, value in (filters or {}).items():
                page.select_option(f"#{item}", value)
                page.get_by_role("button", name="Apply Filters").click()
                page.wait_for_load_state("networkidle")
            if saved_report:
                sel = page.locator("select[id$='_saved_reports']").first
                pick = latest_saved_report(sel.locator("option").all_inner_texts(), saved_report)
                if not pick:
                    raise RuntimeError(f"no saved report named '{saved_report} <date>'")
                # the dropdown's shown text can disagree with the server-side view, so always switch away and back
                other = next(t for t in sel.locator("option").all_inner_texts() if t.strip() != pick.strip())
                for label in (other, pick):
                    with page.expect_response(lambda r: "wwv_flow.ajax" in r.url):
                        page.locator("select[id$='_saved_reports']").first.select_option(label=label)
                    page.wait_for_load_state("networkidle")
            ids = {n: page.locator(f"input[name='{n}']").first.get_attribute("value")
                   for n in ("p_flow_id", "p_flow_step_id", "p_instance")}
            return page.evaluate(
                """async ({f, s, i}) => (await fetch(`/apexp/wwv_flow.show?p_flow_id=${f}&p_flow_step_id=${s}&p_instance=${i}&p_request=CSV`, {credentials: 'include'})).text()""",
                {"f": ids["p_flow_id"], "s": ids["p_flow_step_id"], "i": ids["p_instance"]},
            )
        finally:
            browser.close()


class Run:
    """One ingestion run: source row, run row, per-record version/asset helpers, error log."""

    def __init__(self, conn, code: str, kind: str, description: str, params: dict):
        self.conn, self.now = conn, datetime.now(timezone.utc)
        self.stats = {"records": 0, "new_versions": 0, "unchanged": 0, "errors": 0}
        with conn.cursor() as cur:
            cur.execute("INSERT INTO data_source(code,kind,description) VALUES(%s,%s,%s) "
                        "ON CONFLICT (code) DO UPDATE SET code=EXCLUDED.code RETURNING id", (code, kind, description))
            self.ds = cur.fetchone()[0]
            cur.execute("INSERT INTO ingestion_run(data_source_id,parameters,started_at,status) VALUES(%s,%s,%s,'running') RETURNING id",
                        (self.ds, json.dumps(params), self.now))
            self.run = cur.fetchone()[0]
        conn.commit()

    def version(self, cur, locator: str, content: dict):
        """Return new source_record_version id, or None when identical content was already stored."""
        cur.execute("INSERT INTO raw_source_record(data_source_id,source_locator) VALUES(%s,%s) "
                    "ON CONFLICT (data_source_id,source_locator) DO UPDATE SET source_locator=EXCLUDED.source_locator RETURNING id",
                    (self.ds, locator))
        raw = cur.fetchone()[0]
        cur.execute("INSERT INTO source_record_version(raw_source_record_id,ingestion_run_id,content,content_sha256,observed_at) "
                    "VALUES(%s,%s,%s,%s,%s) ON CONFLICT (raw_source_record_id,content_sha256) DO NOTHING RETURNING id",
                    (raw, self.run, json.dumps(content, ensure_ascii=False, default=str), sha(content), self.now))
        row = cur.fetchone()
        self.stats["new_versions" if row else "unchanged"] += 1
        if row:
            ver = row[0]
        else:  # identical content stored earlier (possibly before a different version): point the presence at it
            cur.execute("SELECT id FROM source_record_version WHERE raw_source_record_id=%s AND content_sha256=%s", (raw, sha(content)))
            ver = cur.fetchone()[0]
        cur.execute("INSERT INTO source_record_presence(ingestion_run_id,raw_source_record_id,source_record_version_id) VALUES(%s,%s,%s) "
                    "ON CONFLICT (ingestion_run_id,raw_source_record_id) DO UPDATE SET source_record_version_id=EXCLUDED.source_record_version_id",
                    (self.run, raw, ver))
        return row[0] if row else None

    @staticmethod
    def asset(cur, id_type: str, id_value: str, namespace: str, profile_table: str, attrs: dict, ver):
        """Find the asset by identifier or create it (with profile); returns asset id."""
        cur.execute("SELECT asset_id FROM asset_identifier WHERE id_type=%s AND id_value=%s AND namespace=%s LIMIT 1",
                    (id_type, id_value, namespace))
        if (r := cur.fetchone()):
            asset = r[0]
        else:
            cur.execute("INSERT INTO asset DEFAULT VALUES RETURNING id")
            asset = cur.fetchone()[0]
            cur.execute("INSERT INTO asset_identifier(asset_id,id_type,id_value,namespace,source_record_version_id) VALUES(%s,%s,%s,%s,%s)",
                        (asset, id_type, id_value, namespace, ver))
        cur.execute(f"INSERT INTO {profile_table}(asset_id,attributes) VALUES(%s,%s) "
                    f"ON CONFLICT (asset_id) DO UPDATE SET attributes={profile_table}.attributes || EXCLUDED.attributes",
                    (asset, json.dumps(attrs, ensure_ascii=False, default=str)))
        return asset

    @staticmethod
    def add_identifier(cur, asset: int, id_type: str, id_value: str, namespace: str, ver):
        cur.execute("SELECT 1 FROM asset_identifier WHERE asset_id=%s AND id_type=%s AND id_value=%s AND namespace=%s",
                    (asset, id_type, id_value, namespace))
        if not cur.fetchone():
            cur.execute("INSERT INTO asset_identifier(asset_id,id_type,id_value,namespace,source_record_version_id) VALUES(%s,%s,%s,%s,%s)",
                        (asset, id_type, id_value, namespace, ver))

    def error(self, exc: Exception, location: str):
        self.stats["errors"] += 1
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO ingestion_error(ingestion_run_id,error_type,message,location) VALUES(%s,%s,%s,%s)",
                        (self.run, type(exc).__name__, str(exc), location))
        self.conn.commit()

    def finish(self) -> dict:
        with self.conn.cursor() as cur:
            cur.execute("UPDATE ingestion_run SET finished_at=now(), status=%s WHERE id=%s",
                        ("completed_with_errors" if self.stats["errors"] else "completed", self.run))
        self.conn.commit()
        return {**self.stats, "run_id": self.run}
