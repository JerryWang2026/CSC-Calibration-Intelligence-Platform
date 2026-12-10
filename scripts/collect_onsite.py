"""Onsite calibration schedule collector (read-only xlsx).

  python scripts/collect_onsite.py [--xlsx FILE] [--fy 2027] [--force]
Reads sheet 'Record FY<year>' of '02 onsite/01 CSC Cal Onsite record.xlsx' (fiscal year starts in October,
so Oct 2026 - Sep 2027 is FY2027). Rows are grouped by the marker rows in the 'No' column:
In progress / Schedule Confirmed / Waiting schedule / Potential; rows above the first marker are completed jobs.
Board types are the model columns (4145, 6570, Cabernet, ...) holding a quantity.
"""
import argparse
import json
import re
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402
from collect_matrix import copy_open_file  # noqa: E402

REL = Path("00 General - TM-CSC Calibration team") / "02 onsite" / "01 CSC Cal Onsite record.xlsx"
MARKERS = {  # marker text prefix -> section code
    "in progress": "progress",
    "schedule": "confirmed",
    "waiting": "waiting",
    "potent": "potential",
}
COL = {"status": 4, "who": 12, "days": 14, "no": 17, "activity": 18, "customer": 19, "province": 20, "oss": 23, "start": 24, "end": 25,
       "memo": 26, "module_qty": 27, "sys_qty": 28, "total_qty": 29, "manager": 30}
FIRST_MODEL_COL = 33


def current_fy(today: date) -> int:
    return today.year + 1 if today.month >= 10 else today.year


def day(v):
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int, float)) and 30000 < v < 80000:  # Excel serial typed into a date cell
        return (date(1899, 12, 30) + timedelta(days=int(v))).isoformat()
    s = L.clean(v)
    if (m := DATE_RE.fullmatch(s.strip())):
        return date(*map(int, m.groups())).isoformat()
    return s or None


DATE_RE = re.compile(r"(\d{4})[/.\-年](\d{1,2})[/.\-月](\d{1,2})日?")
LEG_RE = re.compile(DATE_RE.pattern + r"\s*[（(]\s*([^）)]+?)\s*[）)]")


def legs(start, end) -> dict | None:
    """Per-person dates when people take turns on one job, written as '2026/10/20（Wantao）\\n2026/10/29（Qing）'
    in the start and end cells. Returns {name: [start, end]} or None for a plain single date."""
    found = {}
    for i, v in enumerate((start, end)):
        for y, mo, d, who in LEG_RE.findall(v if isinstance(v, str) else ""):
            found.setdefault(who.strip(), [None, None])[i] = date(int(y), int(mo), int(d)).isoformat()
    return found or None


def parse(ws):
    rows = list(ws.iter_rows(values_only=True))
    header = rows[1]
    models = {i: str(h) for i, h in enumerate(header) if i >= FIRST_MODEL_COL and h is not None and str(h) != "Fail information"}
    section = "completed"
    out = []
    for n, r in enumerate(rows[2:], start=3):
        def g(k):
            i = COL[k]
            return r[i] if i < len(r) else None
        who, no, cust = L.clean(g("who")), g("no"), L.clean(g("customer"))
        if isinstance(no, str) and not cust and not who:
            text = no.strip().lower()
            for prefix, code in MARKERS.items():
                if text.startswith(prefix):
                    section = code
            continue
        if not cust or who == "Who":
            continue
        sec = section
        lg = legs(g("start"), g("end"))
        start, end = day(g("start")), day(g("end"))
        if lg:
            start = min((s for s, _ in lg.values() if s), default=None)
            end = max((e for _, e in lg.values() if e), default=None)
        # job listed in the top block without a completion date and not yet ended = still in progress
        if sec == "completed" and not day(g("status")) and end and end >= date.today().isoformat():
            sec = "progress"
        boards = {}
        for i, name in models.items():
            v = r[i] if i < len(r) else None
            if isinstance(v, (int, float)) and v:
                boards[name] = int(v) if float(v).is_integer() else v
        out.append({
            "section": sec, "row": n, "who": who, "customer": cust, "province": L.clean(g("province")),
            "oss": L.clean(g("oss")).replace("\n", " "), "start": start, "end": end, "legs": lg,
            "days": L.clean(g("days")), "memo": L.clean(g("memo")), "module_qty": L.clean(g("module_qty")),
            "total_qty": L.clean(g("total_qty")), "manager": L.clean(g("manager")), "done_date": day(g("status")),
            "boards": boards,
        })
    return out


def ingest(conn, xlsx: Path, fy: int, fp: str):
    import openpyxl
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "wb.xlsx"
        copy_open_file(xlsx, tmp)
        wb = openpyxl.load_workbook(tmp, read_only=True, data_only=True)
        name = f"Record FY{fy}"
        if name not in wb.sheetnames:
            raise SystemExit(f"sheet {name} not found in {xlsx.name}")
        items = parse(wb[name])
        wb.close()
    run = L.Run(conn, "onsite_record", "excel", "CSC Cal Onsite record workbook", {"file": xlsx.name, "fy": fy, "fingerprint": fp})
    seen = {}
    for it in items:
        key = it["oss"].split(" ")[0] or f"{it['customer']}|{it['section']}"
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            key += f"#{seen[key]}"
        run.stats["records"] += 1
        try:
            with conn.transaction(), conn.cursor() as cur:
                run.version(cur, f"onsite:FY{fy}:{key}", it)
        except Exception as e:
            run.error(e, f"onsite:FY{fy}:{key}")
    return run.finish()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--xlsx", type=Path)
    ap.add_argument("--fy", type=int, default=current_fy(date.today()))
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    L.load_env()
    xlsx = a.xlsx or (L.onedrive_root() / REL)
    if not xlsx.exists():
        print(f"workbook not found: {xlsx}", file=sys.stderr)
        return 1
    import psycopg
    with psycopg.connect() as conn:
        fp = f"{L.fingerprint(xlsx)}|FY{a.fy}"
        if not a.force and L.unchanged_since_last_run(conn, "onsite_record", fp):
            print(json.dumps({"skipped": "file unchanged since last run"}))
            return 0
        print(json.dumps(ingest(conn, xlsx, a.fy, fp)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
