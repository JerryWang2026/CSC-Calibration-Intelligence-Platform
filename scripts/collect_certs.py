"""Certificate-folder collector. Scans '<root>/<ID>/*.pdf' and records one cert per file.

  python scripts/collect_certs.py [--root DIR]
For '<ID>_YYYYMMDD*.pdf', the filename date is the calibration date. Infineon Wuxi
certificates named '<SN> - <serial>_Certificate.pdf' store the SN in the filename and
calibration date in PDF text. Only those Infineon PDFs are opened; scanned PDFs use OCR
when Tesseract is installed.
content_sha256 holds a fingerprint of (relative path, size, mtime), not a file-content hash.
"""
import argparse
import hashlib
import io
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402

REL = Path("01 Calibration Standard Reports of Calibration")
PARSER = "filename-content-v2"
NAME_RE = re.compile(r"^(?P<id>.+?)_(?P<d>\d{8})(?:\D.*)?\.pdf$", re.I)
INFINEON_RE = re.compile(
    r"^(?P<sn>[A-Z0-9]+(?:\.[A-Z0-9]+)+)\s*-\s*[^_\s]+_Certificate(?:.*)?\.pdf$",
    re.I,
)
DATE_RE = re.compile(
    r"\d{4}年\d{1,2}月\d{1,2}日"
    r"|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}"
    r"|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}"
    r"|\d{8}"
)
CALIBRATION_DATE_RE = re.compile(
    r"(?:date\s+of\s+calibration|calibration\s+date|date\s+calibrated|"
    r"calibrated\s+on|calibration\s+performed\s+on|校准日期)\s*[:：\-]?\s*("
    + DATE_RE.pattern
    + r")",
    re.I,
)


def parse_certificate_filename(filename: str, folder_id: str):
    """Return extracted ID, SN, date, date source, and parse error."""
    m = NAME_RE.match(filename)
    if m:
        try:
            cal = datetime.strptime(m["d"], "%Y%m%d").date()
            return m["id"], None, cal, "filename", None
        except ValueError:
            return m["id"], None, None, None, f"invalid date {m['d']}"

    infineon = INFINEON_RE.match(filename)
    if infineon:
        return folder_id, infineon["sn"], None, None, None

    return folder_id, None, None, None, "file name does not match a supported certificate pattern"


def parse_calibration_date(text: str):
    """Find one unambiguous date adjacent to a calibration-date label."""
    matches = CALIBRATION_DATE_RE.findall(text)
    if not matches:
        raise ValueError("calibration date label not found in PDF text")

    formats = (
        "%Y年%m月%d日",
        "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d",
        "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y",
        "%d %B %Y", "%d %b %Y",
        "%Y%m%d",
    )
    dates = set()
    for raw in matches:
        for fmt in formats:
            try:
                dates.add(datetime.strptime(raw, fmt).date())
                break
            except ValueError:
                continue
        else:
            raise ValueError(f"invalid calibration date {raw!r}")

    if len(dates) != 1:
        raise ValueError("multiple different calibration dates found in PDF text")
    return dates.pop()


def extract_pdf_calibration_date(path: Path):
    from pypdf import PdfReader

    text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    try:
        return parse_calibration_date(text)
    except ValueError as e:
        if str(e) != "calibration date label not found in PDF text":
            raise

    if not shutil.which("tesseract"):
        raise RuntimeError(
            "calibration date was not extractable as text; install Tesseract OCR to read scanned PDFs"
        )

    import fitz
    import pytesseract
    from PIL import Image

    ocr_text = []
    with fitz.open(str(path)) as document:
        for page in document:
            pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            image = Image.open(io.BytesIO(pixmap.tobytes("png")))
            ocr_text.append(pytesseract.image_to_string(image))
    return parse_calibration_date("\n".join(ocr_text))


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
                    extracted_id, extracted_sn, cal, date_source, err = parse_certificate_filename(
                        f.name, folder.name
                    )
                    with conn.transaction(), conn.cursor() as cur:
                        cur.execute("INSERT INTO cert_document(ingestion_run_id,file_locator,content_sha256) VALUES(%s,%s,%s) "
                                    "ON CONFLICT (file_locator,content_sha256) DO NOTHING RETURNING id", (run.run, rel, fp))
                        r = cur.fetchone()
                        if r is None:
                            run.stats["unchanged"] += 1
                            cur.execute("SELECT id FROM cert_document WHERE file_locator=%s AND content_sha256=%s",
                                        (rel, fp))
                            doc = cur.fetchone()
                            if doc is None:
                                raise RuntimeError(f"certificate record disappeared: {rel}")
                            doc_id = doc[0]
                            cur.execute("SELECT 1 FROM cert_parse_record WHERE cert_document_id=%s AND parser_version=%s",
                                        (doc_id, PARSER))
                            if cur.fetchone():
                                continue
                        else:
                            run.stats["new_versions"] += 1
                            doc_id = r[0]

                    if extracted_sn:
                        try:
                            cal = extract_pdf_calibration_date(f)
                            date_source = "content"
                        except Exception as e:
                            err = f"could not extract calibration date from PDF: {e}"

                    with conn.transaction(), conn.cursor() as cur:
                        cur.execute("INSERT INTO cert_parse_record(cert_document_id,parser_version,extracted_id,extracted_sn,calibration_date,date_source,error) "
                                    "VALUES(%s,%s,%s,%s,%s,%s,%s)",
                                    (doc_id, PARSER, extracted_id, extracted_sn, cal, date_source, err))
                except Exception as e:
                    run.error(e, rel)
        print(json.dumps(run.finish()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
