"""Certificate-folder collector. Scans '<root>/<ID>/<ID>_YYYYMMDD*.pdf' and records one cert per file.

  python scripts/collect_certs.py [--root DIR]
Confirmed: the date in the file name is the calibration date.
Most files are OneDrive cloud-only (~21 GB), so contents are NOT read; content_sha256 holds a
fingerprint of (relative path, size, mtime) instead. Files not matching the pattern get an error parse record.
"""
import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402

REL = Path("01 Calibration Standard Reports of Calibration")
PARSER = "filename-v1"
NAME_RE = re.compile(r"^(?P<id>.+?)_(?P<d>\d{8})(?:\D.*)?\.pdf$", re.I)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path)
    a = ap.parse_args()
    L.load_env()
    root = a.root or (L.onedrive_root() / REL)
    if not root.is_dir():
        print(f"cert root not found: {root}", file=sys.stderr)
        return 1
    import psycopg
    with psycopg.connect() as conn:
        run = L.Run(conn, "cert_folder", "folder", "Standards calibration certificate folder", {"root": root.name})
        for folder in sorted(p for p in root.iterdir() if p.is_dir()):
            for f in folder.rglob("*.pdf"):
                rel = f.relative_to(root).as_posix()
                run.stats["records"] += 1
                try:
                    st = f.stat()
                    fp = hashlib.sha256(f"{rel}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()
                    m = NAME_RE.match(f.name)
                    cal, err = None, None
                    if m:
                        try:
                            cal = datetime.strptime(m["d"], "%Y%m%d").date()
                        except ValueError:
                            err = f"invalid date {m['d']}"
                    else:
                        err = "file name does not match ID_YYYYMMDD.pdf"
                    with conn.transaction(), conn.cursor() as cur:
                        cur.execute("INSERT INTO cert_document(ingestion_run_id,file_locator,content_sha256) VALUES(%s,%s,%s) "
                                    "ON CONFLICT (file_locator,content_sha256) DO NOTHING RETURNING id", (run.run, rel, fp))
                        r = cur.fetchone()
                        if r is None:
                            run.stats["unchanged"] += 1
                            continue
                        run.stats["new_versions"] += 1
                        cur.execute("INSERT INTO cert_parse_record(cert_document_id,parser_version,extracted_id,calibration_date,date_source,error) "
                                    "VALUES(%s,%s,%s,%s,%s,%s)",
                                    (r[0], PARSER, m["id"] if m else folder.name, cal, "filename" if cal else None, err))
                except Exception as e:
                    run.error(e, rel)
        print(json.dumps(run.finish()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
