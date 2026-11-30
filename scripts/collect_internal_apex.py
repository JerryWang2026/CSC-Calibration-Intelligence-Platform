"""Internal-device APEX collector (NI_CALIBRATED_INSTRUMENTS), filtered to one location (default CN-SHA).

  python scripts/collect_internal_apex.py --fetch | --csv FILE [--location CN-SHA]
Asset identifiers are namespaced by location because Instrument ID repeats across sites.
"""
import argparse
import csv
import io
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402

PAGE_URL = "https://apex.natinst.com/apexp/f?p=NI_CALIBRATED_INSTRUMENTS:1"


def pdate(s):
    s = L.clean(s)
    if not s:
        return None
    for fmt in ("%d-%b-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unparseable date {s!r}")


def pint(s):
    s = L.clean(s)
    return int(float(s)) if s else None


def ingest(conn, rows, location):
    run = L.Run(conn, "internal_apex", "website", "Internal calibrated instruments (APEX NI_CALIBRATED_INSTRUMENTS:1)",
                {"location": location})
    for row in rows:
        if L.clean(row.get("Location Name")) != location:
            continue
        run.stats["records"] += 1
        dev = L.clean(row.get("Instrument ID"))
        try:
            with conn.transaction(), conn.cursor() as cur:
                if not dev:
                    raise ValueError("row has no Instrument ID")
                ver = run.version(cur, f"{location}:{dev}", row)
                if ver is None:
                    continue
                attrs = {k: L.clean(row.get(k)) for k in ("Model", "Manufacturer", "Description", "Status", "Station At", "Owning Org")}
                asset = run.asset(cur, "device_id", dev, location, "internal_device_profile", attrs, ver)
                sn = L.clean(row.get("Instrument Serial Num"))
                if sn:
                    run.add_identifier(cur, asset, "sn", sn, location, ver)
                cur.execute("INSERT INTO internal_cal_record(device_asset_id,source_record_version_id,calibration_date,interval_months,calibration_due) "
                            "VALUES(%s,%s,%s,%s,%s)",
                            (asset, ver, pdate(row.get("Calibration Date")), pint(row.get("Calib Interval")), pdate(row.get("Calibration Due"))))
        except Exception as e:
            run.error(e, f"{location}:{dev}")
    return run.finish()


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--fetch", action="store_true")
    g.add_argument("--csv", type=Path)
    ap.add_argument("--location", default="CN-SHA")
    a = ap.parse_args()
    L.load_env()
    text = L.apex_csv(PAGE_URL) if a.fetch else a.csv.read_text(encoding="utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows or "Instrument ID" not in rows[0]:
        print("unexpected export; nothing ingested", file=sys.stderr)
        return 1
    import psycopg
    with psycopg.connect() as conn:
        print(json.dumps(ingest(conn, rows, a.location)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
