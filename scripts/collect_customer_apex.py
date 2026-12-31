"""Customer-board APEX collector: fetch the Backlog CSV (or read a saved one) and ingest it.

Usage:
  python scripts/collect_customer_apex.py --fetch      # log in to APEX, export CSV, ingest
  python scripts/collect_customer_apex.py --csv FILE   # ingest a saved export (offline)

Rules (confirmed): task key is SO#; when SO# is empty the SN is the key (newest Dock Date first);
DTG is days remaining, stored unrounded with the collection time. Read-only on APEX.
Credentials/DB settings come from environment or the ignored .env (APEX_USER, APEX_PASS, PG*).
"""
import argparse
import csv
import hashlib
import io
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
LOGIN_URL = "https://apex.natinst.com/apexp/f?p=NIAPEXMENU:101"
PAGE_URL = "https://apex.natinst.com/apexp/f?p=123:12"
REQUIRED_COLS = ("SO#", "Service Status", "DTG", "Dock Date")
SOURCE_CODE = "customer_apex"
NAMESPACE = "customer"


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


def fetch_csv() -> str:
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
            page.goto(f"{PAGE_URL}:{session}" if session else PAGE_URL, wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle")
            ids = {n: page.locator(f"input[name='{n}']").first.get_attribute("value")
                   for n in ("p_flow_id", "p_flow_step_id", "p_instance")}
            return page.evaluate(
                """async ({f, s, i}) => (await fetch(`/apexp/wwv_flow.show?p_flow_id=${f}&p_flow_step_id=${s}&p_instance=${i}&p_request=CSV`, {credentials: 'include'})).text()""",
                {"f": ids["p_flow_id"], "s": ids["p_flow_step_id"], "i": ids["p_instance"]},
            )
        finally:
            browser.close()


def parse_date(s: str):
    s = (s or "").strip()
    if not s:
        return None
    for fmt in ("%d-%b-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unparseable date {s!r}")


def parse_dtg(s: str):
    s = (s or "").strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        raise ValueError(f"unparseable DTG {s!r}")


def sha(row: dict) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def select_rows(rows: list[dict]):
    """Yield (key_kind, key, row); SN-fallback duplicates keep only the newest Dock Date."""
    out, fallback = [], {}
    placeholders = {"", "n/a", "na", "none", "null", "-"}
    for r in rows:
        so, sn = r.get("SO#", "").strip(), r.get("SN", "").strip()
        if so.lower() in placeholders:
            so = ""
        if so:
            out.append(("SO", so, r))
        elif sn:
            fallback.setdefault(sn, []).append(r)
        else:
            out.append((None, "", r))
    for sn, rs in fallback.items():
        def dkey(r):
            try:
                return parse_date(r.get("Dock Date")) or datetime.min.date()
            except ValueError:
                return datetime.min.date()
        out.append(("SN_FALLBACK", sn, max(rs, key=dkey)))
    return out


def ingest(conn, rows: list[dict], params: dict) -> dict:
    now = datetime.now(timezone.utc)
    stats = {"rows": len(rows), "new_versions": 0, "unchanged": 0, "errors": 0, "new_tasks": 0}
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO data_source(code,kind,description) VALUES(%s,'website','Customer board calibration backlog (APEX 123:12)') "
            "ON CONFLICT (code) DO UPDATE SET code=EXCLUDED.code RETURNING id", (SOURCE_CODE,))
        ds = cur.fetchone()[0]
        cur.execute("INSERT INTO ingestion_run(data_source_id,parameters,started_at,status) VALUES(%s,%s,%s,'running') RETURNING id",
                    (ds, json.dumps(params), now))
        run = cur.fetchone()[0]
    conn.commit()

    for kind, key, row in select_rows(rows):
        try:
            with conn.transaction():
                if kind is None:
                    raise ValueError("row has neither SO# nor SN")
                dtg, dock = parse_dtg(row.get("DTG")), parse_date(row.get("Dock Date"))
                sn = row.get("SN", "").strip()
                with conn.cursor() as cur:
                    locator = f"{kind}:{key}"
                    cur.execute("INSERT INTO raw_source_record(data_source_id,source_locator) VALUES(%s,%s) "
                                "ON CONFLICT (data_source_id,source_locator) DO UPDATE SET source_locator=EXCLUDED.source_locator RETURNING id",
                                (ds, locator))
                    raw = cur.fetchone()[0]
                    cur.execute("INSERT INTO source_record_version(raw_source_record_id,ingestion_run_id,content,content_sha256,observed_at) "
                                "VALUES(%s,%s,%s,%s,%s) ON CONFLICT (raw_source_record_id,content_sha256) DO NOTHING RETURNING id",
                                (raw, run, json.dumps(row, ensure_ascii=False), sha(row), now))
                    v = cur.fetchone()
                    if v is None:
                        stats["unchanged"] += 1
                        cur.execute("INSERT INTO customer_task_presence(ingestion_run_id,task_id,source_record_version_id) "
                                    "SELECT %s, l.task_id, ver.id FROM customer_task_source_link l, source_record_version ver "
                                    "WHERE l.data_source_id=%s AND l.key_kind=%s AND l.source_task_key=%s "
                                    "AND ver.raw_source_record_id=%s AND ver.content_sha256=%s "
                                    "ON CONFLICT DO NOTHING", (run, ds, kind, key, raw, sha(row)))
                        continue
                    ver = v[0]
                    stats["new_versions"] += 1

                    task = None
                    cur.execute("SELECT task_id FROM customer_task_source_link WHERE data_source_id=%s AND key_kind=%s AND source_task_key=%s",
                                (ds, kind, key))
                    if (t := cur.fetchone()):
                        task = t[0]
                    if task is None:
                        asset = None
                        if sn:
                            cur.execute("SELECT asset_id FROM asset_identifier WHERE id_type='sn' AND id_value=%s AND namespace=%s LIMIT 1", (sn, NAMESPACE))
                            if (a := cur.fetchone()):
                                asset = a[0]
                        if asset is None:
                            cur.execute("INSERT INTO asset DEFAULT VALUES RETURNING id")
                            asset = cur.fetchone()[0]
                            attrs = {k: row.get(k, "") for k in ("Part Number", "PN Desc", "Manufacturer", "Customer")}
                            cur.execute("INSERT INTO customer_board_profile(asset_id,attributes) VALUES(%s,%s)", (asset, json.dumps(attrs, ensure_ascii=False)))
                            if sn:
                                cur.execute("INSERT INTO asset_identifier(asset_id,id_type,id_value,namespace,source_record_version_id) VALUES(%s,'sn',%s,%s,%s)",
                                            (asset, sn, NAMESPACE, ver))
                        # TODO(confirm): an SO# appearing for a board with an open SN-fallback task is linked to that task.
                        if kind == "SO":
                            cur.execute("SELECT l.task_id FROM customer_task_source_link l JOIN customer_cal_task t ON t.id=l.task_id "
                                        "WHERE l.data_source_id=%s AND l.key_kind='SN_FALLBACK' AND t.board_asset_id=%s LIMIT 1", (ds, asset))
                            if (f := cur.fetchone()):
                                task = f[0]
                        if task is None:
                            cur.execute("INSERT INTO customer_cal_task(board_asset_id) VALUES(%s) RETURNING id", (asset,))
                            task = cur.fetchone()[0]
                            stats["new_tasks"] += 1
                        cur.execute("INSERT INTO customer_task_source_link(task_id,data_source_id,key_kind,source_task_key) VALUES(%s,%s,%s,%s)",
                                    (task, ds, kind, key))
                    cur.execute("INSERT INTO customer_task_observation(task_id,source_record_version_id,observed_at,dtg_days,dock_date,service_status) "
                                "VALUES(%s,%s,%s,%s,%s,%s)",
                                (task, ver, now, dtg, dock, row.get("Service Status", "").strip() or None))
                    cur.execute("INSERT INTO customer_task_presence(ingestion_run_id,task_id,source_record_version_id) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                                (run, task, ver))
        except Exception as e:  # keep going; record per-row failure
            stats["errors"] += 1
            with conn.cursor() as cur:
                cur.execute("INSERT INTO ingestion_error(ingestion_run_id,error_type,message,location) VALUES(%s,%s,%s,%s)",
                            (run, type(e).__name__, str(e), f"{kind}:{key}"))
            conn.commit()

    with conn.cursor() as cur:
        cur.execute("UPDATE ingestion_run SET finished_at=now(), status=%s WHERE id=%s",
                    ("completed_with_errors" if stats["errors"] else "completed", run))
    conn.commit()
    stats["run_id"] = run
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--fetch", action="store_true")
    g.add_argument("--csv", type=Path)
    args = ap.parse_args()
    load_env()
    import collectlib as L
    text = L.apex_csv(PAGE_URL, {"P12_LOCATION": "SHANGHAI"}, saved_report="CSC Calibration") if args.fetch else args.csv.read_text(encoding="utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows or "SN" not in rows[0]:
        print("export has no rows or unexpected header; nothing ingested", file=sys.stderr)
        return 1
    missing = [c for c in REQUIRED_COLS if c not in rows[0]]
    if missing:  # APEX served a different saved report (e.g. all service orders, no DTG): don't overwrite good data
        print(f"export layout changed, missing columns {missing}; nothing ingested", file=sys.stderr)
        return 1
    import psycopg
    with psycopg.connect() as conn:
        stats = ingest(conn, rows, {"mode": "fetch" if args.fetch else "csv", "page": "123:12"})
    print(json.dumps(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
