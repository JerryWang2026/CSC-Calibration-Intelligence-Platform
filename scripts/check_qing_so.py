"""Check Qing's onsite DUT serial numbers against the 2026 SLA Onsite SO list."""
import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402
import check_onsite as C  # noqa: E402

DEFAULT_WORKBOOK = Path(r"C:\Users\wwang\Emerson\TM-SLA report - Documents\SLA_2026.xlsx")
SHEET = "Raw data_without formulas"
CACHE = L.ROOT / ".local" / "cache" / "dut_lists.json"
QING_NAME = "qing"


def norm_sn(value) -> str:
    sn = str(value or "").strip().upper()
    return sn[:-2] if sn.endswith(".0") else sn


def is_qing(job: dict) -> bool:
    people = [p.strip().casefold() for p in re.split(r"[/,，、&+]| and ", job.get("who") or "") if p.strip()]
    people.extend(str(p).strip().casefold() for p in (job.get("legs") or {}))
    return QING_NAME in people


def qing_devices(conn, cache_path: Path) -> tuple[dict, list[dict]]:
    with conn.cursor() as cur:
        cur.execute(C.ONSITE_SQL, (f"onsite:FY{C.current_fy(date.today())}:%",))
        jobs = [content for (content,) in cur.fetchall()
                if content.get("section") in ("completed", "progress") and is_qing(content)]

    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else {}
    rows_by_oss = {}
    for key, entry in cache.items():
        parts = key.rsplit("|", 1)
        if len(parts) != 2:
            continue
        rows = entry.get("rows") or []
        for number in parts[1].split(","):
            if number and (number not in rows_by_oss or len(rows) > len(rows_by_oss[number])):
                rows_by_oss[number] = rows

    devices = {}
    unverified = []
    for job in jobs:
        numbers = C.oss_numbers(job.get("oss", ""))
        if not numbers:
            unverified.append({"oss": "", "customer": job.get("customer", ""), "reason": "Qing 的现场排班没有 OSS 编号"})
            continue
        for number in numbers:
            dut_rows = rows_by_oss.get(number)
            if dut_rows is None:
                unverified.append({"oss": f"OSS-{number}", "customer": job.get("customer", ""),
                                   "reason": "没有对应的 DUT 清单检查缓存"})
                continue
            if not dut_rows:
                unverified.append({"oss": f"OSS-{number}", "customer": job.get("customer", ""),
                                   "reason": "DUT 清单中没有可核对的 SN"})
                continue
            for row in dut_rows:
                sn = norm_sn(row.get("sn"))
                if not sn:
                    continue
                device = devices.setdefault(sn, {"sn": sn, "oss": set(), "customer": set(),
                                                 "model": set(), "dut_status": set()})
                device["oss"].add(f"OSS-{number}")
                device["customer"].add(job.get("customer", ""))
                if row.get("model"):
                    device["model"].add(str(row["model"]))
                if row.get("status"):
                    device["dut_status"].add(str(row["status"]))

    normalized = {
        sn: {**item,
             "oss": "、".join(sorted(item["oss"])),
             "customer": "、".join(sorted(filter(None, item["customer"]))),
             "model": "、".join(sorted(item["model"])),
             "dut_status": "、".join(sorted(item["dut_status"]))}
        for sn, item in devices.items()
    }
    return normalized, unverified


def onsite_so_serials(workbook: Path, targets: set[str]) -> set[str]:
    import openpyxl

    wb = openpyxl.load_workbook(workbook, read_only=True, data_only=True)
    try:
        if SHEET not in wb.sheetnames:
            raise ValueError(f"workbook is missing sheet '{SHEET}'")
        ws = wb[SHEET]
        header = next(ws.iter_rows(min_row=1, max_row=1, values_only=True))
        names = {str(value).strip().casefold(): i for i, value in enumerate(header) if value is not None}
        so_i = names.get("so number")
        sn_i = names.get("incoming serial number")
        service_i = names.get("service type")
        missing = [name for name, idx in (("SO Number", so_i), ("Incoming Serial Number", sn_i),
                                          ("Service Type", service_i)) if idx is None]
        if missing:
            raise ValueError("workbook sheet is missing required columns: " + ", ".join(missing))

        first = min(so_i, sn_i, service_i) + 1
        last = max(so_i, sn_i, service_i) + 1
        serials = set()
        for row in ws.iter_rows(min_row=2, min_col=first, max_col=last, values_only=True):
            sn = norm_sn(row[sn_i + 1 - first])
            if sn not in targets:
                continue
            so = str(row[so_i + 1 - first] or "").strip()
            service = str(row[service_i + 1 - first] or "").casefold()
            if so and "onsite" in service:
                serials.add(sn)
        return serials
    finally:
        wb.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="print results without storing")
    ap.add_argument("--workbook", type=Path, default=None)
    args = ap.parse_args()
    L.load_env()
    workbook = args.workbook or Path(os.environ.get("SLA_REPORT_PATH", str(DEFAULT_WORKBOOK)))

    import psycopg
    with psycopg.connect() as conn:
        devices, unverified = qing_devices(conn, CACHE)
        if not devices and not unverified:
            status, found = "no_jobs", set()
        elif not workbook.is_file():
            status, found = "error", set()
            error = f"SLA workbook not found: {workbook}"
        else:
            try:
                found = onsite_so_serials(workbook, set(devices))
            except ValueError as exc:
                status, found, error = "error", set(), str(exc)
            else:
                status = "ok"

        missing = ([dict(device, state="missing") for sn, device in sorted(devices.items()) if sn not in found]
                   if status == "ok" else [])
        summary = {
            "status": status, "workbook": str(workbook), "total_sns": len(devices),
            "with_onsite_so": len(found), "missing": len(missing), "unverified": len(unverified),
            "message": error if status == "error" else "",
        }
        if args.dry:
            print(json.dumps({"summary": summary, "missing": missing, "unverified_items": unverified},
                             ensure_ascii=False))
            return 1 if status == "error" else 0

        run = L.Run(conn, "qing_so_check", "filesystem", "Qing onsite DUT serial numbers checked against SLA Onsite SO list",
                    {"workbook": str(workbook), "sheet": SHEET})
        with conn.transaction(), conn.cursor() as cur:
            run.version(cur, "qing-so:summary", summary)
        for item in missing + [dict(row, state="unverified") for row in unverified]:
            key = item.get("sn") or item.get("oss") or item.get("customer") or "unknown"
            with conn.transaction(), conn.cursor() as cur:
                run.version(cur, f"qing-so:{item['state']}:{key}", item)
        if status == "error":
            run.error(RuntimeError(summary["message"]), str(workbook))
        print(json.dumps({**run.finish(), **summary}, ensure_ascii=False))
        return 1 if status == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
