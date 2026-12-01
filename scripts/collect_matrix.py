"""China Matrix collector (read-only xlsx, sheet 'Cal Matrix').

  python scripts/collect_matrix.py [--xlsx FILE]
Confirmed: Down ratio == 100 means the matrix is down. Each run stores a full snapshot (matrix_status).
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

REL = Path("00 General - TM-CSC Calibration team") / "03 Technical" / "00 China Matrix 2027.xlsx"
HEADER_ROW = 3


def to_date(v):
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else None


def to_ratio(v):
    try:
        return float(str(v).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None


def copy_open_file(src: Path, dst: Path):
    """Plain open() is denied while Excel holds the workbook; the Win32 CopyFile call still succeeds."""
    try:
        shutil.copyfile(src, dst)
    except PermissionError:
        import ctypes
        if not ctypes.windll.kernel32.CopyFileW(str(src), str(dst), False):
            raise ctypes.WinError()


def ingest(conn, xlsx: Path, fp: str):
    import openpyxl
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "wb.xlsx"
        copy_open_file(xlsx, tmp)
        wb = openpyxl.load_workbook(tmp, read_only=True, data_only=True)
        run = L.Run(conn, "china_matrix", "excel", "China Matrix workbook, Cal Matrix sheet", {"file": xlsx.name, "fingerprint": fp})
        down = 0
        for n, r in enumerate(wb["Cal Matrix"].iter_rows(min_row=HEADER_ROW + 1, values_only=True), start=HEADER_ROW + 1):
            bc = L.clean(r[0])
            if not bc:
                continue
            run.stats["records"] += 1
            ratio = to_ratio(r[2])
            try:
                with conn.transaction(), conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO matrix_status(ingestion_run_id,row_number,booking_class,pn,down_ratio,is_down,downtime_start,downtime_end,reason,note,standards_info) "
                        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (run.run, n, bc, L.clean(r[1]) or None, ratio, ratio == 100, to_date(r[3]), to_date(r[4]),
                         L.clean(r[5]) or None, L.clean(r[6]) or None, L.clean(r[8]) or None))
                    down += ratio == 100
            except Exception as e:
                run.error(e, f"row:{n}")
        wb.close()
    return {**run.finish(), "down": down}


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
        if not a.force and L.unchanged_since_last_run(conn, "china_matrix", fp):
            print(json.dumps({"skipped": "file unchanged since last run"}))
            return 0
        print(json.dumps(ingest(conn, xlsx, fp)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
