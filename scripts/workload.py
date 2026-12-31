"""Monthly workload exports for onsite and observed Inlab tasks."""
import json
import ntpath
import re
import sys
import tempfile
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import check_onsite


SQL = """
WITH latest AS (
    SELECT DISTINCT ON (r.parameters->>'fy') r.id, r.started_at, r.parameters->>'fy' AS fy
    FROM ingestion_run r
    JOIN data_source s ON s.id = r.data_source_id
    WHERE s.code = 'onsite_record' AND r.status = 'completed' AND r.parameters->>'fy' IS NOT NULL
      AND EXISTS (SELECT 1 FROM source_record_presence p WHERE p.ingestion_run_id = r.id)
    ORDER BY r.parameters->>'fy', r.id DESC
)
SELECT latest.fy, latest.started_at, rr.source_locator, v.content
FROM latest
JOIN source_record_presence p ON p.ingestion_run_id = latest.id
JOIN raw_source_record rr ON rr.id = p.raw_source_record_id
LEFT JOIN LATERAL (
    SELECT v.content FROM source_record_version v
    WHERE v.id = p.source_record_version_id
       OR (p.source_record_version_id IS NULL AND v.raw_source_record_id = rr.id
           AND v.ingestion_run_id <= latest.id)
    ORDER BY v.id DESC LIMIT 1
) v ON true
ORDER BY latest.fy, rr.source_locator
"""

CHECK_SQL = """
WITH latest AS (
    SELECT DISTINCT ON (r.parameters->>'fy') r.id, r.started_at, r.parameters->>'fy' AS fy
    FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id
    WHERE s.code = 'onsite_check' AND r.status = 'completed' AND r.parameters->>'fy' IS NOT NULL
      AND EXISTS (SELECT 1 FROM source_record_presence p WHERE p.ingestion_run_id = r.id)
    ORDER BY r.parameters->>'fy', r.id DESC
)
SELECT latest.fy, latest.started_at, rr.source_locator, v.content
FROM latest JOIN source_record_presence p ON p.ingestion_run_id = latest.id
JOIN raw_source_record rr ON rr.id = p.raw_source_record_id
LEFT JOIN source_record_version v ON v.id = p.source_record_version_id
"""

PEOPLE = re.compile(r"[/,，、&+;；\n]|\s+and\s+", re.I)


def quantity(value):
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return None
    try:
        n = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not n.is_finite() or n < 0 or n != n.to_integral_value():
        return None
    return int(n)


def make_row(fy, locator, content, today):
    who = content.get("who") or ""
    people = list(dict.fromkeys(p.strip() for p in PEOPLE.split(who) if p.strip())) or ["未指派"]
    raw_date = str(content.get("done_date") or "").strip()
    try:
        done = date.fromisoformat(raw_date)
    except ValueError:
        done = None
    date_issue = "缺完成日期" if not raw_date else "完成日期格式异常" if not done else ""
    if done and done > today:
        date_issue, done = "完成日期在未来", None

    total = quantity(content.get("total_qty"))
    return {
        "fy": str(fy), "locator": locator, "date": done.isoformat() if done else "",
        "raw_date": raw_date, "date_issue": date_issue, "who": who or "未指派", "people": people,
        "customer": str(content.get("customer") or ""), "oss": str(content.get("oss") or ""),
        "start": str(content.get("start") or ""), "end": str(content.get("end") or ""),
        "total": total,
        "actual": None, "actual_fail": None, "actual_other": None, "actual_group": "",
        "actual_shared": False, "actual_attributable": False, "actual_source": "", "actual_checked": "",
    }


def load(conn, today):
    with conn.cursor() as cur:
        cur.execute(SQL)
        raw = cur.fetchall()
    sources = {}
    rows = []
    for fy, started, locator, content in raw:
        sources[str(fy)] = started.astimezone().strftime("%Y-%m-%d %H:%M")
        if not isinstance(content, dict):
            raise ValueError(f"Missing onsite source version for {locator}")
        if content.get("section") == "completed":
            rows.append(make_row(fy, locator, content, today))
    rows.sort(key=lambda r: (r["date"], r["oss"], r["locator"]), reverse=True)
    return {"available": bool(sources), "sources": sources, "rows": rows}


def legacy_dut_counts(check, checked_at, cache):
    """Recover a legacy check only from a matching cached DUT workbook."""
    step = next((s for s in check.get("steps", []) if s.get("name") in ("02 DUT 清单", "DUT 清单")), None)
    if not step or step.get("status") != "ok":
        return None
    match = re.fullmatch(r"(\d+)(?: 台| · (\d+) fail)", step.get("text") or "")
    if not match:
        return None
    total, fails = int(match.group(1)), int(match.group(2) or 0)
    folder = ntpath.normcase(ntpath.normpath(step.get("path") or ""))
    nums = set(check_onsite.oss_numbers(check.get("oss") or ""))
    candidates = []
    for key, entry in cache.items():
        file, sep, ids = key.rpartition("|")
        if not sep or ntpath.normcase(ntpath.normpath(ntpath.dirname(file))) != folder:
            continue
        filename = ntpath.basename(file)
        if not (step.get("msg") == filename or (step.get("msg") or "").startswith(filename + "（")):
            continue
        if not set(ids.split(",")) <= nums:
            continue
        fp = str(entry.get("fp") or "").split(":")
        if len(fp) != 3 or fp[0] != "v4" or not fp[2].isdigit() or int(fp[2]) > int(checked_at.timestamp() * 1_000_000_000):
            continue
        rows = entry.get("rows")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            continue
        if len(rows) != total or sum("fail" in str(r.get("status") or "").lower() for r in rows) != fails:
            continue
        counts = check_onsite.dut_counts(rows)
        candidates.append((counts["pass"], counts["fail"], counts["other"]))
    if not candidates or len(set(candidates)) != 1:
        return None
    passed, failed, other = candidates[0]
    return {"pass": passed, "fail": failed, "other": other}


def attach_actuals(conn, data, today, cache_path=check_onsite.CACHE):
    """Attach latest checked DUT counts without double-counting shared folders."""
    with conn.cursor() as cur:
        cur.execute(SQL)
        schedule = cur.fetchall()
        cur.execute(CHECK_SQL)
        checks = cur.fetchall()
    cache = {}
    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                raise ValueError("DUT cache is not an object")
        except (OSError, ValueError) as exc:
            print(f"DUT cache could not be loaded: {exc}", file=sys.stderr)
            cache = {}
    scheduled = []
    for fy, _, locator, content in schedule:
        if not isinstance(content, dict):
            raise ValueError(f"Missing onsite source version for {locator}")
        scheduled.append((str(fy), locator, content, set(check_onsite.oss_numbers(content.get("oss") or ""))))
    groups = []
    for fy, checked, locator, check in checks:
        if not isinstance(check, dict):
            raise ValueError(f"Missing onsite check version for {locator}")
        nums = set(check_onsite.oss_numbers(check.get("oss") or ""))
        matched = [x for x in scheduled if x[0] == str(fy) and nums & x[3]]
        if not nums or not matched:
            continue
        step = next((s for s in check.get("steps", []) if s.get("name") in ("02 DUT 清单", "DUT 清单")), None)
        counts = check.get("dut_counts") if step and step.get("status") == "ok" else None
        source = "check"
        if not isinstance(counts, dict) or any(type(counts.get(k)) is not int or counts[k] < 0 for k in ("pass", "fail", "other")):
            counts = legacy_dut_counts(check, checked, cache)
            source = "cache"
        covered = set().union(*(x[3] for x in matched))
        date_rows = [make_row(fy, loc, c, today) for _, loc, c, _ in matched if c.get("section") == "completed"]
        months = {r["date"][:7] for r in date_rows if r["date"]}
        attributable = (covered == nums and len(date_rows) == len(matched)
                        and all(r["date"] for r in date_rows) and len(months) == 1)
        groups.append({"id": locator, "members": {x[1] for x in matched}, "counts": counts,
                       "source": source, "checked": checked.astimezone().strftime("%Y-%m-%d %H:%M"),
                       "attributable": attributable, "exact": covered == nums})
    ambiguous = {member for group in groups for member in group["members"]
                 if sum(member in other["members"] for other in groups) > 1}
    for group in groups:
        if group["members"] & ambiguous:
            group["exact"] = False
    for row in data["rows"]:
        matches = [g for g in groups if row["locator"] in g["members"]]
        if len(matches) != 1 or not matches[0]["exact"]:
            continue
        group = matches[0]
        counts = group["counts"]
        row.update(actual_group=group["id"], actual_shared=len(group["members"]) > 1,
                   actual_attributable=group["attributable"], actual_checked=group["checked"])
        if counts is not None:
            row.update(actual=counts["pass"] + counts["fail"], actual_fail=counts["fail"],
                       actual_other=counts["other"], actual_source=group["source"])


def write_excel(path: Path, data: dict):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Onsite workload"
    columns = ["Fiscal year", "Completion date", "Date review", "Customer", "OSS", "People",
               "Start", "End", "Actual Qty (Pass + Fail)", "Fail Qty", "Other status Qty",
               "Scheduled Total Qty", "Actual Qty review", "Checked at", "Quantity source", "DUT group", "Source record"]
    ws.append(columns)
    for row in data["rows"]:
        date_issue = {"缺完成日期": "Missing completion date", "完成日期格式异常": "Invalid completion date",
                      "完成日期在未来": "Future completion date"}.get(row["date_issue"], "")
        qty_issue = ("DUT quantity unavailable" if row["actual"] is None else
                     "Cannot allocate to month" if not row["actual_attributable"] else
                     "Other statuses need review" if row["actual_other"] else
                     "Shared list; counted once per month" if row["actual_shared"] else "")
        ws.append([row["fy"], row["date"] or row["raw_date"], date_issue, row["customer"], row["oss"], row["who"],
                   row["start"], row["end"], row["actual"], row["actual_fail"], row["actual_other"], row["total"],
                   qty_issue, row["actual_checked"], row["actual_source"], row["actual_group"], row["locator"]])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = "s"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for i, width in enumerate((13, 18, 24, 28, 27, 24, 14, 14, 26, 12, 20, 20, 35, 20, 17, 34, 34), 1):
        ws.column_dimensions[get_column_letter(i)].width = width
    inlab = data.get("inlab", {"available": False, "rows": []})
    if inlab["available"]:
        sheet = wb.create_sheet("Inlab received")
        sheet.append(["Task key", "Model", "SN", "Part number", "Customer", "Last observed status",
                      "TAT at last seen (workdays)", "DTG at observation (days)", "Dock date", "Estimated due",
                      "Value observed at", "Last seen", "Latest backlog", "Dock review"])
        for row in inlab["rows"]:
            tat = {"未填": "Missing", "日期异常": "Invalid date"}.get(row["tat"], row["tat"].replace("预警", "warning"))
            sheet.append([row["key"], row["model"], row["sn"], row["pn"], row["customer"], row["status"],
                          tat, row["dtg"], row["dock"], row["due"], row["observed"], row["seen"],
                          "Present" if row["current"] else "Not present; completion unknown",
                          {"缺 Dock 日期": "Missing Dock date", "Dock 日期在未来": "Future Dock date"}.get(row["date_issue"], "")])
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for i, width in enumerate((22, 18, 18, 20, 32, 28, 24, 25, 16, 20, 20, 20, 35, 22), 1):
            sheet.column_dimensions[get_column_letter(i)].width = width
    info = wb.create_sheet("Read me")
    for row in [
        ("Scope", "Latest successful imported snapshot per fiscal year; one completed schedule row is one project."),
        ("History", "Past monthly totals may change when the source changes; month-end snapshots are not locked."),
        ("Date", "Only valid, non-future completion dates are included in monthly totals; review other rows."),
        ("People", "A shared project appears for each listed person; quantities are not allocated between people."),
        ("Actual Qty", "Pass and Fail rows in the checked DUT list; other statuses need review. Schedule Total Qty is separate."),
        ("Shared DUT", "Shared lists are repeated in detail but counted once per month. Lists spanning months or missing dates cannot be allocated."),
        ("DUT source", "Counts come from the latest successful close-out check, or a matching saved DUT cache for legacy checks."),
        ("Inlab", "Observed backlog tasks grouped by Dock date, not completed calibrations; incomplete historical coverage."),
        ("Inlab status", "Latest observed status, not a completion determination; absence from the latest backlog does not mean completed."),
        ("Inlab times", "TAT is measured at last seen; DTG and estimated due are from the last recorded source observation."),
        ("Inlab people", "No personnel filter is available for Inlab; the onsite person filter does not affect Inlab."),
        ("Inlab coverage", f"{inlab['first']} to {inlab['last']}" if inlab["available"] else "Unavailable"),
        ("Sources", "; ".join(f"FY{fy}: {at}" for fy, at in sorted(data["sources"].items()))),
    ]:
        info.append(row)
    info.column_dimensions["A"].width = 18
    info.column_dimensions["B"].width = 110
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".xlsx", delete=False) as out:
            temp = Path(out.name)
        wb.save(temp)
        temp.replace(path)
    finally:
        wb.close()
        if temp is not None:
            temp.unlink(missing_ok=True)


def as_json(data):
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
