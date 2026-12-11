"""Onsite service-order collector: APEX Global RMA Backlog, Location SHANGHAI, saved report '114. CSC Onsite Open Order'.

  python scripts/collect_onsite_so.py --fetch        # log in to APEX and export the report
  python scripts/collect_onsite_so.py --csv FILE     # ingest a saved export (offline)
The report lists onsite SOs that are still open; an empty export means every onsite SO is closed.
Each run is stored even when empty, so 'latest run has no rows' = all closed (load_open reads it back).
"""
import argparse
import csv
import io
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402

PAGE_URL = "https://apex.natinst.com/apexp/f?p=123:12"
REPORT = "CSC Onsite Open Order"
NEED = ("SO#", "Customer", "Service Type")  # header check: a login/error page must not look like "all closed"

LATEST_SQL = """
SELECT r.id, r.started_at FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id
WHERE s.code = 'onsite_so' AND r.status LIKE 'completed%%' ORDER BY r.id DESC LIMIT 1
"""
ROWS_SQL = """
SELECT v.content FROM source_record_presence p JOIN source_record_version v ON v.id = p.source_record_version_id
WHERE p.ingestion_run_id = %s ORDER BY v.content->>'SO#', v.content->>'SN'
"""


def load_open(conn):
    """(checked_at, rows) of the latest successful run, or (None, []) if the report was never fetched."""
    with conn.cursor() as cur:
        cur.execute(LATEST_SQL)
        last = cur.fetchone()
        if not last:
            return None, []
        cur.execute(ROWS_SQL, (last[0],))
        return last[1], [c for (c,) in cur.fetchall()]


def oss_in(row: dict) -> set[str]:
    """OSS numbers (1xxxxx) mentioned anywhere in an APEX row, e.g. 'OSS-107265' in Notes or Hwsa Contract No."""
    return set(re.findall(r"(?<!\d)(1\d{5})(?!\d)", " ".join(str(v) for v in row.values() if v)))


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--fetch", action="store_true")
    g.add_argument("--csv", type=Path)
    a = ap.parse_args()
    L.load_env()
    text = (L.apex_csv(PAGE_URL, {"P12_LOCATION": "SHANGHAI"}, saved_report=REPORT) if a.fetch
            else a.csv.read_text(encoding="utf-8-sig"))
    rd = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    missing = [c for c in NEED if c not in (rd.fieldnames or [])]
    if missing:
        print(f"unexpected export (missing columns {missing}); not stored", file=sys.stderr)
        return 1
    rows = [{k: L.clean(v) for k, v in r.items() if k} for r in rd]
    rows = [r for r in rows if any(r.values())]
    import psycopg
    with psycopg.connect() as conn:
        run = L.Run(conn, "onsite_so", "apex", f"APEX open onsite service orders ({REPORT}, SHANGHAI)",
                    {"report": REPORT, "location": "SHANGHAI"})
        for i, r in enumerate(rows):
            key = "|".join(filter(None, [r.get("SO#"), r.get("SR#"), r.get("SN")])) or str(i)
            run.stats["records"] += 1
            try:
                with conn.transaction(), conn.cursor() as cur:
                    run.version(cur, f"onsiteso:{key}", r)
            except Exception as e:
                run.error(e, key)
        print(json.dumps({**run.finish(), "open": len(rows)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
