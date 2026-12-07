"""Borrow List / Standards List collector (read-only xlsx).

  python scripts/collect_standards.py [--xlsx FILE]
Confirmed: ID<->SN mapping comes from the 'Standards List' sheet (Sheet1 is only borrow events and is not used here).
The 'Calibration Date' sheet adds calibration records for known IDs.
'DeactiveOfStandardsList' rows are stored raw (locator deactive:<ID>) for the dashboard's device search only.
"""
import argparse
import json
import shutil
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402

NS = "CN-SHA"
REL = Path("00 General - TM-CSC Calibration team") / "01 BorrowList&Standards list 2026.xlsx"


def to_date(v):
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else None


def sheet_rows(wb, name):
    it = wb[name].iter_rows(values_only=True)
    header = [L.clean(h) for h in next(it)]
    for r in it:
        yield {h: v for h, v in zip(header, r) if h}, r


def ingest(conn, xlsx: Path, fp: str):
    import openpyxl
    # copy first: the workbook is often open in Excel; never touch the original
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "wb.xlsx"
        shutil.copyfile(xlsx, tmp)
        wb = openpyxl.load_workbook(tmp, read_only=True, data_only=True)
        run = L.Run(conn, "standards_list", "excel", "Borrow List & Standards list workbook", {"file": xlsx.name, "fingerprint": fp})

        for row, _ in sheet_rows(wb, "Standards List"):
            dev = L.clean(row.get("ID"))
            if not dev:
                continue
            run.stats["records"] += 1
            try:
                with conn.transaction(), conn.cursor() as cur:
                    ver = run.version(cur, f"standards:{dev}", row)
                    if ver is None:
                        continue
                    attrs = {k: L.clean(row.get(k)) for k in ("Model", "Manufacture", "Description", "Type", "Cal Vendor", "Active or Deactive", "Station_at")}
                    asset = run.asset(cur, "device_id", dev, NS, "internal_device_profile", attrs, ver)
                    sn = L.clean(row.get("SN"))
                    if sn:
                        run.add_identifier(cur, asset, "sn", sn, NS, ver)
                    ci = L.clean(row.get("CI"))
                    cur.execute("INSERT INTO internal_cal_record(device_asset_id,source_record_version_id,calibration_date,interval_months,calibration_due) "
                                "VALUES(%s,%s,%s,%s,%s)",
                                (asset, ver, to_date(row.get("Cal Date")), int(float(ci)) if ci else None, to_date(row.get("Due"))))
            except Exception as e:
                run.error(e, f"standards:{dev}")

        it = wb["Calibration Date"].iter_rows(values_only=True)
        next(it)
        for r in it:
            dev, sn = L.clean(r[0]), L.clean(r[1])
            if not dev:
                continue
            run.stats["records"] += 1
            content = {"ID": dev, "SN": sn, "Calibration Date": r[2], "Calib Interval": r[3], "Calibration Due": r[4]}
            try:
                with conn.transaction(), conn.cursor() as cur:
                    ver = run.version(cur, f"caldate:{dev}", content)
                    if ver is None:
                        continue
                    asset = run.asset(cur, "device_id", dev, NS, "internal_device_profile", {}, ver)
                    ci = L.clean(r[3])
                    cur.execute("INSERT INTO internal_cal_record(device_asset_id,source_record_version_id,calibration_date,interval_months,calibration_due) "
                                "VALUES(%s,%s,%s,%s,%s)", (asset, ver, to_date(r[2]), int(float(ci)) if ci else None, to_date(r[4])))
            except Exception as e:
                run.error(e, f"caldate:{dev}")

        # retired devices live on their own sheet; kept raw only so they are searchable but never counted as in service
        for row, _ in sheet_rows(wb, "DeactiveOfStandardsList"):
            dev = L.clean(row.get("ID"))
            if not dev:
                continue
            run.stats["records"] += 1
            try:
                with conn.transaction(), conn.cursor() as cur:
                    run.version(cur, f"deactive:{dev}", row)
            except Exception as e:
                run.error(e, f"deactive:{dev}")
        wb.close()
    return run.finish()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--xlsx", type=Path)
    ap.add_argument("--force", action="store_true", help="re-read even if the file looks unchanged")
    a = ap.parse_args()
    L.load_env()
    xlsx = a.xlsx or (L.onedrive_root() / REL)
    if not xlsx.exists():
        print(f"workbook not found: {xlsx}", file=sys.stderr)
        return 1
    import psycopg
    with psycopg.connect() as conn:
        fp = L.fingerprint(xlsx)
        if not a.force and L.unchanged_since_last_run(conn, "standards_list", fp):
            print(json.dumps({"skipped": "file unchanged since last run"}))
            return 0
        print(json.dumps(ingest(conn, xlsx, fp)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
