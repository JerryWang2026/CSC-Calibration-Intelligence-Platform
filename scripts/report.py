"""Daily report + dashboard from the database: Excel (.xlsx) and a static HTML page.

  python scripts/report.py [--out DIR] [--window-days 30]
Default rules (placeholder until the rule engine exists; window is NOT yet confirmed by the user):
  customer task: due = observation time + DTG working days (Mon–Fri, DTG unrounded); overdue when due < now.
  internal device: due = latest calibration_due; overdue when < today; 'due soon' within --window-days.
"""
import argparse
import functools
import html
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402
import i18n  # noqa: E402
import onsite_mail as M  # noqa: E402
import collect_safety  # noqa: E402
import workload  # noqa: E402
from collect_onsite_so import PAGE_URL as SO_URL, load_open  # noqa: E402

SHANGHAI_ORG = "CSC"  # Shanghai rows carry Org=CSC in the APEX export (inferred from SO 5816163; the live fetch also filters Location=SHANGHAI)

MODEL_RE = re.compile(r"\b(PXIE?|PXI|PCIE?|USB|SCXI|SCB|TB|cDAQ|cRIO|NI)[- ]?(\d{3,5}[A-Z]?)\b", re.I)


def board_model(desc: str | None) -> str:
    """'CCA,PXIE-4112 DUAL OUTPUT…' -> 'PXIe-4112'; falls back to the description."""
    if not desc:
        return ""
    m = MODEL_RE.search(desc.replace("NI PXI", "PXI"))
    if not m:
        return desc
    fam = m.group(1).upper().replace("PXIE", "PXIe").replace("PCIE", "PCIe").replace("CDAQ", "cDAQ").replace("CRIO", "cRIO")
    return f"{fam}-{m.group(2).upper()}"


CUSTOMER_SQL = """
SELECT DISTINCT ON (o.task_id)
       sl.key_kind, sl.source_task_key, sn.id_value AS sn, p.attributes->>'Part Number' AS pn,
              p.attributes->>'PN Desc' AS pdesc, p.attributes->>'Customer' AS cust, o.service_status, o.dtg_days, o.dock_date, o.observed_at
FROM customer_task_observation o
JOIN customer_task_presence pr ON pr.task_id = o.task_id AND pr.source_record_version_id = o.source_record_version_id
  AND pr.ingestion_run_id = (SELECT max(r.id) FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id
                             WHERE s.code = 'customer_apex' AND r.status LIKE 'completed%%'
                               AND EXISTS (SELECT 1 FROM customer_task_presence x WHERE x.ingestion_run_id = r.id))
JOIN customer_cal_task t ON t.id = o.task_id
JOIN customer_board_profile p ON p.asset_id = t.board_asset_id
JOIN customer_task_source_link sl ON sl.task_id = t.id
JOIN source_record_version v ON v.id = o.source_record_version_id
LEFT JOIN asset_identifier sn ON sn.asset_id = t.board_asset_id AND sn.id_type = 'sn'
WHERE v.content->>'Org' = %s
ORDER BY o.task_id, o.observed_at DESC, o.id DESC
"""

INTERNAL_SQL = """
WITH latest AS (
    SELECT max(r.id) AS id FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id
    WHERE s.code = 'standards_list' AND r.status LIKE 'completed%%'
      AND EXISTS (SELECT 1 FROM source_record_presence x WHERE x.ingestion_run_id = r.id)
)
SELECT v.content
FROM source_record_presence p
JOIN latest ON latest.id = p.ingestion_run_id
JOIN raw_source_record rr ON rr.id = p.raw_source_record_id AND rr.source_locator LIKE 'standards:%%'
JOIN LATERAL (SELECT content FROM source_record_version WHERE id = p.source_record_version_id
              OR (p.source_record_version_id IS NULL AND raw_source_record_id = rr.id) ORDER BY id DESC LIMIT 1) v ON true
"""

ONSITE_SQL = INTERNAL_SQL.replace("'standards_list'", "'onsite_record'").replace("'standards:%%'", "'onsite:%%'")
CHECK_SQL = INTERNAL_SQL.replace("'standards_list'", "'onsite_check'").replace("'standards:%%'", "'onsitecheck:%%'")
CHECK_RANK = {"fail": 0, "warn": 1, "wait": 2, "ok": 3}


def load_onsite_check(conn):
    """Close-out checklist per on-site job (scripts/check_onsite.py), problems first."""
    with conn.cursor() as cur:
        cur.execute(CHECK_SQL)
        rows = [c for (c,) in cur.fetchall()]
    return sorted(rows, key=lambda c: (CHECK_RANK.get(c["status"], 9), c.get("end") or ""), reverse=False)


def load_qing_so_check(conn):
    """Latest comparison of Qing's onsite DUT serial numbers with the SLA Onsite SO list."""
    sql = """
    WITH latest AS (
        SELECT r.id, r.status, r.started_at
        FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id
        WHERE s.code = 'qing_so_check'
        ORDER BY r.id DESC LIMIT 1
    )
    SELECT latest.status, latest.started_at, rr.source_locator, v.content
    FROM latest
    LEFT JOIN source_record_presence p ON p.ingestion_run_id = latest.id
    LEFT JOIN raw_source_record rr ON rr.id = p.raw_source_record_id
    LEFT JOIN source_record_version v ON v.id = p.source_record_version_id
    ORDER BY rr.source_locator
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    if not rows:
        return None
    run_status, checked_at = rows[0][:2]
    contents = {loc: content for _, _, loc, content in rows if loc and content}
    summary = contents.get("qing-so:summary", {})
    return {**summary, "run_status": run_status, "checked_at": checked_at,
            "missing_items": [c for loc, c in contents.items() if loc.startswith("qing-so:missing:")],
            "unverified_items": [c for loc, c in contents.items() if loc.startswith("qing-so:unverified:")]}


DEACTIVE_SQL = INTERNAL_SQL.replace("'standards:%%'", "'deactive:%%'")
ONSITE_SECTIONS = {"progress": (0, "进行中"), "confirmed": (1, "已确认排期"), "waiting": (2, "待排期"), "potential": (3, "潜在需求")}


def load_onsite(conn):
    """Open on-site jobs (completed ones are hidden), ordered by section then start date."""
    out = []
    with conn.cursor() as cur:
        cur.execute(ONSITE_SQL)
        for (c,) in cur.fetchall():
            if c["section"] not in ONSITE_SECTIONS:
                continue
            boards = ", ".join(f"{k}×{v}" for k, v in c["boards"].items())
            when = f"{c['start'] or '?'} ~ {c['end'] or '?'}"
            out.append(dict(order=ONSITE_SECTIONS[c["section"]][0], sec=ONSITE_SECTIONS[c["section"]][1], who=c["who"] or "未指派",
                            when=when, start=c["start"] or "9999", customer=c["customer"], province=c["province"], boards=boards,
                            memo=c["memo"], oss=c["oss"], state="ok", tk="onsite"))
    out.sort(key=lambda r: (r["order"], r["start"]))
    return out


CHANGE_SQL = """
SELECT r.id, r.started_at, rr.source_locator, v.content
FROM ingestion_run r
JOIN data_source s ON s.id = r.data_source_id AND s.code = 'onsite_record'
JOIN source_record_presence p ON p.ingestion_run_id = r.id
JOIN raw_source_record rr ON rr.id = p.raw_source_record_id
JOIN LATERAL (SELECT content FROM source_record_version WHERE id = p.source_record_version_id
              OR (p.source_record_version_id IS NULL AND raw_source_record_id = rr.id AND ingestion_run_id <= r.id) ORDER BY id DESC LIMIT 1) v ON true
WHERE r.status LIKE 'completed%%'
ORDER BY r.id
"""
CHANGE_FIELDS = {"section": "状态", "who": "人员", "start": "开始", "end": "结束", "oss": "OSS", "customer": "客户", "province": "省份",
                 "boards": "板卡", "legs": "轮换日期", "module_qty": "模块数", "total_qty": "总数", "days": "工作日", "manager": "经理", "done_date": "完成日期", "memo": "备注"}
ALLOWANCE_FIELDS = {"who", "start", "end", "legs"}
SECTION_NAMES = {"completed": "已完成", "progress": "进行中", "confirmed": "已确认排期", "waiting": "待排期", "potential": "潜在需求"}


def load_onsite_changes(conn):
    """Field-level edits to the onsite record workbook, found by comparing consecutive collector runs (newest first).
    The sheet row number is ignored (inserting a row above would otherwise flag everything), and so is the automatic
    进行中→已完成 switch the collector derives from the end date."""
    runs: dict[int, tuple] = {}
    with conn.cursor() as cur:
        cur.execute(CHANGE_SQL)
        for rid, at, loc, c in cur.fetchall():
            runs.setdefault(rid, (at, {}))[1][loc] = c

    def val(c, f):
        v = c.get(f)
        if f == "section":
            return SECTION_NAMES.get(v, v or "")
        if f == "boards":
            return ", ".join(f"{k}×{n}" for k, n in (v or {}).items())
        if f == "legs":
            return "；".join(f"{k} {s or '?'}~{e or '?'}" for k, (s, e) in (v or {}).items())
        return "" if v is None else str(v)

    def diff(old, new):
        out = []
        for f, label in CHANGE_FIELDS.items():
            a, b = val(old, f), val(new, f)
            if a == b or (f == "section" and {old.get(f), new.get(f)} == {"completed", "progress"}):
                continue
            out.append((label, a, b, f in ALLOWANCE_FIELDS))
        return out

    changes, prev, since = [], None, None
    for at, cur_recs in runs.values():
        if prev is None:
            prev, since = cur_recs, at
            continue
        fys = {loc.split(":")[1] for loc in cur_recs}
        gone = {l: c for l, c in prev.items() if l not in cur_recs and l.split(":")[1] in fys}
        new = {l: c for l, c in cur_recs.items() if l not in prev}
        # a record whose key changed (e.g. OSS number filled in) shows up as gone + new for the same customer
        for nl, nc in list(new.items()):
            ol = next((l for l, c in gone.items() if c.get("customer") == nc.get("customer")), None)
            if ol:
                prev[nl] = gone.pop(ol)
                del new[nl]
        when = at.astimezone()
        for loc, c in cur_recs.items():
            if loc in prev and (d := diff(prev[loc], c)):
                changes += [dict(at=when, oss=c.get("oss") or "", customer=c.get("customer", ""), field=f, old=a, new=b,
                                 money=m and c.get("section") in ("completed", "progress")) for f, a, b, m in d]
        for loc, c in new.items():
            changes.append(dict(at=when, oss=c.get("oss") or "", customer=c.get("customer", ""), field="新增记录", old="",
                                new=f"{val(c, 'section')} · {c.get('who') or '未指派'} · {c.get('start') or '?'} ~ {c.get('end') or '?'}",
                                money=c.get("section") in ("completed", "progress")))
        for loc, c in gone.items():
            changes.append(dict(at=when, oss=c.get("oss") or "", customer=c.get("customer", ""), field="删除记录",
                                old=f"{val(c, 'section')} · {c.get('who') or '未指派'} · {c.get('start') or '?'} ~ {c.get('end') or '?'}",
                                new="", money=c.get("section") in ("completed", "progress")))
        prev = cur_recs
    changes.sort(key=lambda x: x["at"], reverse=True)
    return {"since": since.astimezone() if since else None, "items": changes}


# holidays.China 'public' also lists half-day holidays for some groups only; they are normal working days
GROUP_HOLIDAYS = {"国际妇女节", "五四青年节", "六一儿童节", "建军节"}


def statutory_holidays(years) -> dict[date, str]:
    """China statutory holiday days only: swapped rest days (休息日) and substitutes (补假) are left out,
    because the make-up working days cancel them out; group-only holidays (妇女节 etc.) are normal days."""
    import holidays  # pip install holidays
    out = {}
    for d, name in holidays.China(years=years, categories=("public",)).items():
        names = [n.strip() for n in name.split(";")]
        if any("休息日" in n or "补假" in n for n in names):
            continue
        real = [n for n in names if n not in GROUP_HOLIDAYS]
        if real:
            out[d] = "; ".join(real)
    return out


def load_allowance(conn, today: date):
    """Travel days per person per OSS for completed and in-progress on-site jobs.
    Calendar days start..end inclusive (weekends count), statutory holidays excluded; in-progress jobs count up to today.
    When people took turns (per-person dates in the sheet, see collect_onsite.legs) each uses their own dates.
    A person's day that falls inside two jobs counts once, for the later-starting job."""
    with conn.cursor() as cur:
        cur.execute(ONSITE_SQL)
        jobs = [c for (c,) in cur.fetchall() if c["section"] in ("completed", "progress")]
    years = {int(d[:4]) for c in jobs for d in (c["start"], c["end"]) if d} or {today.year}
    hol = statutory_holidays(range(min(years), max(years) + 1))
    trips = []  # (job, person, start, end, shared-with note)
    for c in jobs:
        people = [p.strip() for p in re.split(r"[/,，、&+]| and ", c["who"] or "") if p.strip()] or ["未指派"]
        lg = c.get("legs") or {}
        for p in people:
            own = p in lg  # took turns: this person's own dates
            s, e = lg[p] if own else (c["start"], c["end"])
            trips.append((c, p, s and date.fromisoformat(s), e and date.fromisoformat(e), own))
    trips.sort(key=lambda t: (t[2] or date.max, t[3] or date.max))
    owner = {}  # (person, day) -> index of the trip that day is paid under
    for i, (c, p, s, e, _) in enumerate(trips):
        if s and e:
            if c["section"] == "progress":
                e = min(e, today)
            for k in range((e - s).days + 1):
                d = s + timedelta(days=k)
                if d not in hol:
                    owner[(p, d)] = i
    rows = []
    for i, (c, p, s, e, note) in enumerate(trips):
        base = dict(who=p, oss=c["oss"] or "", customer=c["customer"], sec="进行中" if c["section"] == "progress" else "已完成")
        if not (s and e):
            rows.append({**base, "when": "未填日期", "start": "9999", "cal": 0, "hol": "", "overlap": "", "days": 0})
            continue
        if c["section"] == "progress":
            e = min(e, today)
        span = [s + timedelta(days=k) for k in range((e - s).days + 1)]
        h = [d for d in span if d in hol]
        other = [d for d in span if d not in hol and owner.get((p, d)) != i]
        days = len(span) - len(h) - len(other)
        rows.append({**base, "when": f"{s:%m-%d} ~ {e:%m-%d}" + ("（至今天）" if c["section"] == "progress" else "")
                     + ("（轮换，本人日期）" if note else ""),
                     "start": s.isoformat(), "cal": len(span), "days": days,
                     "hol": "、".join(f"{d:%m-%d}" for d in h),
                     "overlap": f"{len(other)} 天算在其他 OSS" if other else ""})
    rows.sort(key=lambda r: (r["who"], r["start"]))
    return rows


TASKS = {  # level, label, row state; criteria follow the existing daily report (日报 rules.json / TASK_DEFS)
    "sendNow": (0, "立即送检 · 联系 vendor", "overdue"),
    "chase": (1, "催办 vendor · 超期未返回", "overdue"),
    "bookOs": (2, "锁定档期 + 报关准备", "due soon"),
    "book": (3, "锁定档期", "due soon"),
    "track": (4, "在途跟踪", "track"),
}


def to_day(v):
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except ValueError:
        return None


def no_midnight(v) -> str:
    """Excel time-only cells (blank date) come through as '00:00:00'; show them as empty."""
    s = L.clean(v)
    return "" if s == "00:00:00" else s


def add_workdays(start: datetime, days: float) -> datetime:
    """start + DTG counted in working days (Mon–Fri); the fractional part is added as-is."""
    whole, frac = int(days), days - int(days)
    d = start
    while whole > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            whole -= 1
    return d + timedelta(days=frac)


def classify(c: dict, today: date, window: int, domestic_days: int = 15):
    """Returns (task key or None, due, send date, oversea). Domestic devices warn at domestic_days, overseas at window.
    A Send Date on/before the last Cal Date is stale (device came back, cell not cleared) and is ignored."""
    due, sent = to_day(c.get("Due")), to_day(c.get("Send Date"))
    cal = to_day(c.get("Cal Date"))
    if sent is not None and cal is not None and cal >= sent:
        sent = None
    oversea = bool(L.clean(c.get("Oversea Vendor")))
    if sent is None and due is not None and due < today:
        key = "sendNow"
    elif sent is None and due is not None and (due - today).days <= (window if oversea else domestic_days):
        key = "bookOs" if oversea else "book"
    elif sent is not None and due is not None and due < today:
        key = "chase"
    elif sent is not None:
        key = "track"
    else:
        key = None
    return key, due, sent, oversea


DEVICE_FIELDS = [("型号", "Model"), ("描述", "Description"), ("SN", "SN"), ("类型", "Type"), ("上次校准", "Cal Date"),
                 ("周期(月)", "CI"), ("到期", "Due"), ("送校日期", "Send Date"), ("Cal vendor", "Cal Vendor"),
                 ("海外 vendor", "Oversea Vendor"), ("Station", "Station_at"), ("MAT", "MAT Status"), ("EOL", "EOL"), ("备注", "Comments")]


def device_card(c: dict, status: str, today: date, window: int, domestic_days: int) -> dict:
    """One searchable record per Standards List row, whatever its status."""
    key, due, _, _ = classify(c, today, window, domestic_days)
    if status.lower() != "active":
        sev, label, due = "n", f"已停用 · {status}" if status else "状态未填", None if status else due
    elif key:
        sev = {"sendNow": "r", "chase": "r", "book": "o", "bookOs": "o", "track": "b"}[key]
        label = TASKS[key][1]
    elif due is None:
        sev, label = "n", "缺到期日"
    else:
        sev, label = "g", "正常"
    if due is not None:
        label += f" · 逾期 {(today - due).days} 天" if due < today else f" · 剩 {(due - today).days} 天"
    fields = []
    for name, col in DEVICE_FIELDS:
        v = L.clean(c.get(col))
        if col in ("Cal Date", "Due", "Send Date", "MAT Status") and to_day(v):
            v = str(to_day(v))
        if v and v != "00:00:00":
            fields.append([name, v])
    return {"id": L.clean(c.get("ID")), "sev": sev, "state": label, "f": fields}


def build(conn, window: int, domestic_days: int = 15, horizon: int = 90):
    now = datetime.now(timezone.utc)
    today = date.today()
    cust = []
    with conn.cursor() as cur:
        cur.execute(CUSTOMER_SQL, (SHANGHAI_ORG,))
        for kind, key, sn, pn, pdesc, customer, status, dtg, dock, obs in cur.fetchall():
            due = add_workdays(obs, float(dtg)) if dtg is not None else None
            state = "unknown" if due is None else "overdue" if due < now else "open"
            cust.append(dict(key=f"{kind}:{key}", sn=sn, pn=pn, model=board_model(pdesc), customer=customer or "", status=status, dtg=dtg, dock=dock, due=due, state=state))
        cust.sort(key=lambda r: (r["due"] is None, r["due"]))
        # only items that need action: overdue or due within the window (plus undeterminable ones)
        cust = [r for r in cust if r["due"] is None or r["due"] <= now + timedelta(days=window)]
        cur.execute(INTERNAL_SQL)
        internal, summary = [], {k: 0 for k in TASKS} | {"none": 0, "active": 0}
        quality = {"active_blank": [], "missing_due": [], "missing_id": 0, "dup_id": [], "bad_date": [], "sent_no_due": [], "sent_future": [],
                   "stale_sent": [], "note_deactive": []}
        weeks: dict = {}
        seen: dict = {}
        devices: list = []
        for (c,) in cur.fetchall():
            dev = L.clean(c.get("ID"))
            status = L.clean(c.get("Active or Deactive"))
            devices.append(device_card(c, status, today, window, domestic_days))
            if not status:
                quality["active_blank"].append(dev)  # status not filled in the sheet: not counted, reported for follow-up
                continue
            if status.lower() != "active":
                continue
            summary["active"] += 1
            if not dev:
                quality["missing_id"] += 1
            else:
                seen[dev] = seen.get(dev, 0) + 1
            for col in ("Due", "Cal Date", "Send Date"):
                raw = L.clean(c.get(col))
                if raw and to_day(raw) is None:
                    quality["bad_date"].append(f"{dev}:{col}")
            key, due, sent, oversea = classify(c, today, window, domestic_days)
            if sent is None and to_day(c.get("Send Date")):
                quality["stale_sent"].append(dev)
            if re.search(r"deactiv", L.clean(c.get("Comments")) or "", re.I):
                quality["note_deactive"].append(dev)
            if sent and sent > today:
                quality["sent_future"].append(dev)
            if due is None:
                quality["missing_due"].append(dev)
            elif sent is None and 0 <= (due - today).days <= horizon:
                wk = due - timedelta(days=due.weekday())
                w = weeks.setdefault(wk, {"dom": 0, "os": 0, "ids": []})
                w["os" if oversea else "dom"] += 1
                w["ids"].append(dev)
            if key is None:
                summary["none"] += 1
                continue
            summary[key] += 1
            level, label, state = TASKS[key]
            if due is None:
                rel = ""
            elif due < today:
                rel = f"逾期 {(today - due).days} 天"
            else:
                rel = f"剩 {(due - today).days} 天"
            internal.append(dict(
                level=level, tk=key, dev=dev, sn=L.clean(c.get("SN")), model=L.clean(c.get("Model")), descr=L.clean(c.get("Description")),
                type=L.clean(c.get("Type")), vendor=L.clean(c.get("Cal Vendor")), oversea=L.clean(c.get("Oversea Vendor")),
                mat=no_midnight(c.get("MAT Status"))[:10], cdate=to_day(c.get("Cal Date")), interval=L.clean(c.get("CI")),
                due=due, sent=sent, sent_days=(today - sent).days if sent else None, rel=rel, task=label,
                station=L.clean(c.get("Station_at")), cards=L.clean(c.get("Support cards")), saving=L.clean(c.get("Saving in 2027?")),
                projection=L.clean(c.get("Projection")), eol=no_midnight(c.get("EOL")),
                comments=L.clean(c.get("Comments")), state=state))
        internal.sort(key=lambda r: (r["level"], r["due"] is None, r["due"] or date.max))
        quality["dup_id"] = sorted(k for k, n in seen.items() if n > 1)
        summary["schedule"] = sorted(weeks.items())
        active_ids = {d["id"] for d in devices}
        cur.execute(DEACTIVE_SQL)
        for (c,) in cur.fetchall():
            if L.clean(c.get("ID")) not in active_ids:
                devices.append(device_card(c, L.clean(c.get("Active or Deactive")) or "Deactive", today, window, domestic_days))
        summary["devices"] = sorted(devices, key=lambda d: d["id"])
        cur.execute("SELECT booking_class, pn, down_ratio, downtime_start, downtime_end, reason, note, standards_info "
                    "FROM matrix_status WHERE ingestion_run_id = (SELECT max(ingestion_run_id) FROM matrix_status) "
                    "ORDER BY is_down DESC, down_ratio DESC NULLS LAST, downtime_end NULLS LAST, row_number")
        matrix = [dict(bc=bc, pn=pn, ratio=ratio, start=s, end=e, reason=reason, note=note, info=info,
                       state="ok" if not ratio else "expired" if e is not None and to_day(e) is not None and to_day(e) < today
                       else "overdue" if ratio == 100 else "due soon")
                  for bc, pn, ratio, s, e, reason, note, info in cur.fetchall()]
    return now, cust, internal, matrix, summary, quality


def write_xlsx(path: Path, now, cust, internal, matrix):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Customer tasks"
    ws.append(["Task key", "Model", "SN", "Part number", "Customer", "Status", "DTG (days)", "Dock date", "Due (obs+DTG)", "State"])
    for r in cust:
        ws.append([r["key"], r["model"], r["sn"], r["pn"], r["customer"], r["status"], float(r["dtg"]) if r["dtg"] is not None else None, r["dock"],
                   r["due"].astimezone().replace(tzinfo=None) if r["due"] else None, r["state"]])
    ws2 = wb.create_sheet("Internal devices")
    ws2.append(["Task", "Device ID", "SN", "Model", "Description", "Type", "Cal vendor", "Oversea vendor", "Last cal date", "Interval (mo)",
                "Due", "Send date", "Days sent", "Relative", "MAT status", "Station", "Support cards", "Saving 2027", "Projection", "EOL", "Comments", "State"])
    for r in internal:
        ws2.append([i18n.translate(r["task"]), r["dev"], r["sn"], r["model"], r["descr"], r["type"], r["vendor"], r["oversea"], r["cdate"], r["interval"],
                    r["due"], r["sent"], r["sent_days"], i18n.translate(r["rel"]), r["mat"], r["station"], r["cards"], r["saving"], r["projection"], r["eol"], r["comments"], r["state"]])
    red = PatternFill("solid", fgColor="F8CBAD")
    amber = PatternFill("solid", fgColor="FFE699")
    ws3 = wb.create_sheet("Matrix down")
    ws3.append(["Booking class", "PN", "Down ratio", "Downtime start", "Downtime end", "Reason", "Note", "State"])
    for r in matrix:
        if r["state"] != "ok":
            ws3.append([r["bc"], r["pn"], float(r["ratio"]), r["start"], r["end"], r["reason"], r["note"],
                        {"overdue": "down", "expired": "window ended, confirm"}.get(r["state"], "partial")])
    for row in ws3.iter_rows(min_row=2):
        for c in row:
            c.fill = red if row[7].value == "down" else amber
    for sheet, col in ((ws, 8), (ws2, 22)):
        for c in sheet[1]:
            c.font = Font(bold=True)
        sheet.freeze_panes = "A2"
        for row in sheet.iter_rows(min_row=2):
            fill = red if row[col - 1].value == "overdue" else amber if row[col - 1].value == "due soon" else None
            if fill:
                for c in row:
                    c.fill = fill
        for column in sheet.columns:
            sheet.column_dimensions[column[0].column_letter].width = min(40, max(len(str(c.value or "")) for c in column) + 2)
    wb.save(path)


@functools.lru_cache(maxsize=None)
def china_calendar(first: int, last: int) -> tuple[frozenset, frozenset]:
    """(days off, make-up working days) per the China State Council holiday schedule, years first..last."""
    import holidays  # pip install holidays
    off, work = set(), set()
    for d, name in holidays.China(years=range(first, last + 1), categories=("public",)).items():
        if any(n.strip() not in GROUP_HOLIDAYS for n in name.split(";")):
            off.add(d)
        work.update(date.fromisoformat(x) for x in re.findall(r"由 (\d{4}-\d{2}-\d{2}) 调休", name))
    return frozenset(off), frozenset(work)


def is_workday(d: date, cal: tuple[frozenset, frozenset]) -> bool:
    off, work = cal
    return d in work or (d.weekday() < 5 and d not in off)


def customer_tat(dock: date | None, today: date) -> tuple[str, bool]:
    """Working days since dock (dock day itself = 0): weekends and China statutory holidays skipped, 调休 days counted."""
    if dock is None:
        return "未填", False
    if dock > today:
        return "日期异常", False
    cal = china_calendar(dock.year, today.year)
    days = sum(is_workday(dock + timedelta(days=k), cal) for k in range(1, (today - dock).days + 1))
    return (f"{days} · 预警" if days > 3 else str(days)), days > 3


def load_inlab_workload(conn, today: date) -> dict:
   """Reconstruct observed customer backlog tasks without inferring completion."""
   with conn.cursor() as cur:
       cur.execute("""
           SELECT min(r.started_at), max(r.started_at), max(r.id)
           FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id
           WHERE s.code = 'customer_apex' AND r.status = 'completed'
             AND EXISTS (SELECT 1 FROM customer_task_presence p WHERE p.ingestion_run_id = r.id)
       """)
       first, last, latest_id = cur.fetchone()
       if latest_id is None:
           return {"available": False, "rows": []}
       cur.execute("""
           SELECT DISTINCT ON (p.task_id)
                  rr.source_locator, v.content, o.dock_date, o.dtg_days, o.observed_at,
                  r.started_at, r.id = %s
           FROM customer_task_presence p
           JOIN ingestion_run r ON r.id = p.ingestion_run_id
           JOIN data_source s ON s.id = r.data_source_id
           JOIN source_record_version v ON v.id = p.source_record_version_id
           JOIN raw_source_record rr ON rr.id = v.raw_source_record_id
           LEFT JOIN customer_task_observation o
             ON o.task_id = p.task_id AND o.source_record_version_id = p.source_record_version_id
           WHERE s.code = 'customer_apex' AND r.status = 'completed'
             AND v.content->>'Org' = %s
           ORDER BY p.task_id, r.id DESC
       """, (latest_id, SHANGHAI_ORG))
       raw = cur.fetchall()
   rows = []
   for key, content, dock, dtg, observed, seen, current in raw:
       if not isinstance(content, dict) or observed is None:
           raise ValueError(f"Missing Inlab observation for {key}")
       local_seen = seen.astimezone()
       date_issue = "缺 Dock 日期" if dock is None else "Dock 日期在未来" if dock > today else ""
       due = add_workdays(observed, float(dtg)).astimezone() if dtg is not None and dtg.is_finite() else None
       rows.append({
           "key": key, "model": board_model(content.get("PN Desc")), "sn": content.get("SN") or "",
           "pn": content.get("Part Number") or "", "customer": content.get("Customer") or "",
           "status": content.get("Service Status") or "", "tat": customer_tat(dock, local_seen.date())[0],
           "dtg": str(dtg) if dtg is not None and dtg.is_finite() else "",
           "dock": dock.isoformat() if dock else "", "date_issue": date_issue,
           "due": due.strftime("%Y-%m-%d %H:%M") if due else "",
           "observed": observed.astimezone().strftime("%Y-%m-%d %H:%M"),
           "seen": local_seen.strftime("%Y-%m-%d %H:%M"), "current": current,
       })
   rows.sort(key=lambda r: (r["dock"], r["key"]), reverse=True)
   return {"available": True, "first": first.astimezone().strftime("%Y-%m-%d %H:%M"),
           "last": last.astimezone().strftime("%Y-%m-%d %H:%M"), "rows": rows}


SOURCE_LABELS = {
    "customer_apex": "客户 APEX",
    "internal_apex": "内部 APEX",
    "onsite_so": "现场 SO",
    "standards_list": "标准清单",
    "china_matrix": "Matrix",
    "onsite_record": "现场排班",
    "onsite_check": "现场检查",
    "qing_so_check": "Qing 检查",
}


def load_source_times(conn):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (s.code) s.code, r.started_at, r.status "
            "FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id "
            "WHERE s.code = ANY(%s) AND r.status LIKE 'completed%%' "
            "ORDER BY s.code, r.id DESC", (list(SOURCE_LABELS),)
        )
        return {code: (started, status) for code, started, status in cur.fetchall()}


def write_html(path: Path, now, cust, internal, matrix, summary, quality, window, domestic=15, horizon=90):
    """Pyramid layout: one-sentence verdict -> area cards -> details on demand (collapsed)."""
    esc = html.escape
    loc = now.astimezone()
    run_id = os.environ.get("CSC_REFRESH_RUN_ID", "")
    source_times = summary.get("source_times", {})
    source_text = []
    for code, label in SOURCE_LABELS.items():
        recorded = source_times.get(code)
        if recorded:
            started, status = recorded
            value = started.astimezone().strftime("%Y-%m-%d %H:%M")
            if status != "completed":
                value += "（有错误）"
        else:
            value = "未记录"
        source_text.append(f"<span>{esc(label)}：{esc(value)}</span>")
    onsite = summary.get("onsite", [])
    for r in cust:
        r["due_s"] = r["due"].astimezone().strftime("%Y-%m-%d %H:%M") if r["due"] else ""
        r["dtg_s"] = f"{r['dtg']}" if r["dtg"] is not None else ""
        r["tat_s"], r["tat_warn"] = customer_tat(r["dock"], loc.date())
    mdown = [r for r in matrix if r["state"] != "ok"]
    ndown = sum(r["state"] == "overdue" for r in matrix)
    nexp = sum(r["state"] == "expired" for r in matrix)
    npart = len(mdown) - ndown - nexp
    n_send, n_chase, n_track = summary["sendNow"], summary["chase"], summary["track"]
    n_soon = summary["book"] + summary["bookOs"]
    urgent = n_send + n_chase
    cust_over = sum(r["state"] == "overdue" for r in cust)
    on_cnt = {s: sum(r["sec"] == s for r in onsite) for s in ("进行中", "已确认排期", "待排期", "潜在需求")}
    dated = [r for r in onsite if r["start"] != "9999"]
    nodate = sum(r["start"] == "9999" for r in onsite if r["sec"] in ("待排期", "潜在需求"))
    checks = summary.get("onsite_check", [])
    ck_fail = sum(c["status"] == "fail" for c in checks)
    ck_warn = sum(c["status"] == "warn" for c in checks)
    ck_ok = sum(c["status"] == "ok" for c in checks)
    qso = summary.get("qing_so") or {}
    qmissing = qso.get("missing_items", [])
    qunverified = qso.get("unverified_items", [])
    if qso.get("status") == "ok" and qso.get("run_status") == "completed":
        q_value = str(len(qmissing))
        q_sev = "r" if qmissing else "o" if qunverified else "g"
        q_sub = f"{qso.get('total_sns', 0)} 个 SN 已查 · {qso.get('with_onsite_so', 0)} 个有 Onsite SO"
        if qunverified:
            q_sub += f" · {len(qunverified)} 项未核实"
    elif qso.get("status") == "no_jobs":
        q_value, q_sev, q_sub = "—", "o", "当前没有 Qing 的现场记录"
    else:
        q_value, q_sev = "未查", "o"
        q_sub = qso.get("message") or "等待成功完成一次检查"

    def short(when):
        return " – ".join(p[5:] if len(p) == 10 else p for p in when.split(" ~ "))

    # level 1 of the pyramid: the single most important conclusion
    if urgent:
        title = f"今天有 {urgent} 台设备需要立即处理"
        lede = [f"{n_send} 台该送未送，{n_chase} 台送出后超期未回。"]
    elif cust_over:
        title = f"{cust_over} 条客户板卡任务已逾期"
        lede = []
    elif n_soon:
        title = f"{n_soon} 台设备即将到期，先锁定档期"
        lede = []
    else:
        title = "今天没有紧急事项"
        lede = []
    rest = []
    if n_soon and urgent:
        rest.append(f"{n_soon} 台临期")
    if ndown:
        rest.append(f"{ndown} 个 Matrix 类别停机")
    if cust:
        rest.append(f"{len(cust)} 条客户板卡任务")
    if ck_fail:
        rest.append(f"{ck_fail} 个现场任务收尾有缺漏")
    if rest:
        lede.append("另有 " + "、".join(rest) + "。")

    share = (f"CSC 校准看板 {loc:%Y-%m-%d}｜{title}｜立即送检 {n_send}｜超期未回 {n_chase}｜临期 {n_soon}"
             f"（国内{domestic}天/海外{window}天）｜在途 {n_track}｜Matrix 停机 {ndown}｜客户任务 {len(cust)}｜现场待办 {len(onsite)}")

    # level 2: one card per area, each row opens its detail
    def row(sev, label, value, target, task="", sub=""):
        sub_html = f"<small>{esc(sub)}</small>" if sub else ""
        return (f"<button class='row' onclick=\"go('{target}','{task}')\"><i class='dot {sev}'></i>"
                f"<span class='lbl'>{esc(label)}{sub_html}</span><b>{value}</b><em>›</em></button>")

    dev_card = "".join([
        row("r", "立即送检", n_send, "d-int", "sendNow", "过期且未送出"),
        row("r", "超期未回", n_chase, "d-int", "chase", "已送出，催 vendor"),
        row("o", "临期", n_soon, "d-int", "book,bookOs", f"国内 {domestic} 天 · 海外 {window} 天内"),
        row("b", "在途", n_track, "d-int", "track", "已送出，未到期"),
    ])
    if dated:
        nx = dated[0]
        verb = "正在进行" if nx["sec"] == "进行中" else "下一个"
        nxt = (f"<div class='next'><span>{verb}</span><strong>{esc(nx['customer'])}</strong>"
               f"<p>{esc(nx['who'])} · {esc(short(nx['when']))}</p><p class='mute'>{esc(nx['boards'] or '板卡未填')}</p></div>")
    else:
        nxt = "<div class='next'><span>下一个</span><strong>暂无已排日期的任务</strong></div>"
    site_card = nxt + "".join([
        row("g", "进行中", on_cnt["进行中"], "d-onsite"),
        row("b", "已确认排期", on_cnt["已确认排期"], "d-onsite"),
        row("n", "待排期", on_cnt["待排期"] + on_cnt["潜在需求"], "d-onsite", "", f"{nodate} 条未填日期" if nodate else ""),
    ] + ([row("r" if ck_fail else "o" if ck_warn else "g", "收尾检查", ck_fail + ck_warn, "d-check", "",
              " · ".join(filter(None, [f"{ck_fail} 个缺漏", f"{ck_warn} 个提醒", f"{ck_ok} 个通过",
                                       f"{len(checks) - ck_fail - ck_warn - ck_ok} 个准备中"])))] if checks else []))
    site_card += row(q_sev, "Qing 漏创 Onsite SO", q_value, "d-qing-so", "", q_sub)
    so_checked, so_rows = summary.get("onsite_so") or (None, [])
    if so_checked is not None:
        so_sub = (f"APEX 114 · {so_checked.astimezone():%m-%d %H:%M} 查询 · "
                  + (f"{len({r.get('SO#') for r in so_rows})} 个 SO" if so_rows else "全部已关闭"))
        site_card += row("o" if so_rows else "g", "未关 Onsite SO", len(so_rows), "d-so", "", so_sub)
    biz_card = "".join([
        row("r" if cust_over else "o" if cust else "n", "客户板卡任务", len(cust), "d-cust", "",
            " · ".join(filter(None, [", ".join(sorted({r["model"] for r in cust if r["model"]})[:4]), f"逾期 {cust_over}"]))),
        row("r" if ndown else "o" if nexp else "n", "Matrix 停机", ndown, "d-matrix", "",
            " · ".join(filter(None, [f"{nexp} 个停机窗口已过期，待确认" if nexp else "", f"另有 {npart} 个部分停机" if npart else ""]))),
    ])
    safety = summary.get("safety") or {}
    snapshot = safety.get("snapshot")
    attempt = safety.get("last_attempt") or {}
    if snapshot:
        incomplete = snapshot["incomplete"]
        complete = snapshot["complete"]
        safety_time = datetime.fromisoformat(snapshot["at"]).astimezone().strftime("%Y-%m-%d %H:%M")
        safety_note = f"上次成功同步：{safety_time}"
        if attempt.get("ok") is False:
            safety_note += " · 最近同步失败，数据可能过期"
        safety_card = (row("r" if incomplete else "g", "未完成", len(incomplete), "d-safety-open", "", "需要跟进的任务")
                       + row("g", "已完成", len(complete), "d-safety-done", "", "Cority 已完成的任务"))
    else:
        incomplete, complete = [], []
        safety_note = "最近同步失败，请登录后重试" if attempt.get("ok") is False else "尚未同步，请登录 Cority"
        safety_card = (row("n", "未完成", "—", "d-safety-open")
                       + row("n", "已完成", "—", "d-safety-done"))
    q_issues = (len(quality["active_blank"]) + len(quality["missing_due"]) + quality["missing_id"] + len(quality["dup_id"])
                + len(quality["bad_date"]) + len(quality["sent_future"]) + len(quality["stale_sent"]) + len(quality["note_deactive"]))

    # level 3: detail tables, collapsed until asked for
    def table(rows, cols, sev, tid=""):
        head = "".join(f"<th class='{'x' if x else ''}'>{esc(h)}</th>" for h, _, x in cols)
        trs = []
        for r in rows:
            tds = []
            for i, (_, k, x) in enumerate(cols):
                dot = f"<i class='dot {sev(r)}'></i>" if i == 0 else ""
                val = esc(str(r[k])) if r[k] is not None else ""
                if tid == "t-cust" and k == "tat_s":
                    dock = r["dock"].isoformat() if r["dock"] else ""
                    tds.append(f"<td class='tat{' red' if r['tat_warn'] else ''}' data-dock='{esc(dock, quote=True)}'>{val}</td>")
                    continue
                tds.append(f"<td class='{'x' if x else ''}'>{dot}{val}</td>")
            trs.append(f"<tr data-task='{r.get('tk', '')}'>{''.join(tds)}</tr>")
        body = "".join(trs)
        empty = "" if rows else "<p class='empty'>没有需要处理的项目。</p>"
        return f"<div class='scroll'><table{f' id={tid}' if tid else ''}><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>{empty}"

    def sec_int(r):
        return {"sendNow": "r", "chase": "r", "book": "o", "bookOs": "o", "track": "b"}.get(r.get("tk"), "n")

    int_cols = [("动作", "task", 0), ("设备 ID", "dev", 0), ("型号", "model", 0), ("描述", "descr", 0), ("Cal vendor", "vendor", 0),
                ("到期", "due", 0), ("相对到期", "rel", 0), ("送校日期", "sent", 0), ("备注", "comments", 0),
                ("SN", "sn", 1), ("海外", "oversea", 1), ("上次校准", "cdate", 1), ("已送(天)", "sent_days", 1), ("MAT", "mat", 1),
                ("Station", "station", 1), ("Support cards", "cards", 1), ("2027省钱", "saving", 1), ("Projection", "projection", 1), ("EOL", "eol", 1)]
    sched = "".join(f"<tr><td>{wk:%Y-%m-%d}</td><td>{w['dom']}</td><td>{w['os']}</td><td>{esc(', '.join(w['ids']))}</td></tr>"
                    for wk, w in summary["schedule"])
    qual = "".join(f"<li>{esc(t)}</li>" for t in [
        f"Active 栏为空 {len(quality['active_blank'])} 条（{', '.join(quality['active_blank']) or '无'}），未计入统计",
        f"缺到期日 {len(quality['missing_due'])} 条（{', '.join(quality['missing_due']) or '无'}）",
        f"缺设备 ID {quality['missing_id']} 条；重复 ID {len(quality['dup_id'])} 个（{', '.join(quality['dup_id']) or '无'}）",
        f"日期格式异常 {len(quality['bad_date'])} 处（{', '.join(quality['bad_date']) or '无'}）",
        f"送校日期在未来 {len(quality['sent_future'])} 条（{', '.join(quality['sent_future']) or '无'}）",
        f"送校日期早于上次校准（已返回、Send Date 未清空，按未送出处理）{len(quality['stale_sent'])} 条（{', '.join(quality['stale_sent']) or '无'}）",
        f"备注写了停用但 Active 栏仍是 Active {len(quality['note_deactive'])} 条（{', '.join(quality['note_deactive']) or '无'}）",
    ])

    def det(did, title_, count, body):
        return f"<details id='{did}'><summary><span>{esc(title_)}</span><b>{count}</b></summary>{body}</details>"

    STEP_ORDER = ["OSS 编号", "服务器文件夹", "01 发货清单", "01 CK-001 版本", "02 DUT 清单", "02 FM-002 版本", "02 FM-003 版本",
                  "03 标准核查", "04 温湿度", "05 证书", "06 校准数据", "SharePoint 归档", "NI 网站"]
    SHORT = {"服务器文件夹": "文件夹", "01 发货清单": "01 发货", "02 DUT 清单": "02 DUT", "03 标准核查": "03 核查",
             "06 校准数据": "06 数据", "SharePoint 归档": "SharePoint", "NI 网站": "NI 网站", "OSS 编号": "OSS", "05 证书": "05 证书", "DUT 清单": "02 DUT",
             "01 CK-001 版本": "CK-001", "02 FM-002 版本": "FM-002", "02 FM-003 版本": "FM-003"}
    mark = {"ok": "✓", "warn": "!", "fail": "✕", "wait": "…"}
    verdict = {"ok": "全部通过", "warn": "需要留意", "fail": "有缺漏", "wait": "准备中"}
    sevc = {"ok": "g", "warn": "o", "fail": "r", "wait": "n"}

    def unc(p):
        return esc(str(PureWindowsPath(p))) if p else ""

    def chip(s):
        if s is None:  # step not reached (an earlier step is missing): keep the slot so columns stay aligned
            return "<li class='s x' aria-hidden='true'></li>"
        inner = (f"<i>{mark[s['status']]}</i><span>{esc(SHORT.get(s['name'], s['name']))}</span><small>{esc(s['text'])}</small>")
        tip = esc(s["name"] + "：" + (s["msg"] or s["text"]))
        if str(s.get("path") or "").startswith("http"):
            return (f"<li class='s {sevc[s['status']]}'><a href='{esc(s['path'])}' target='_blank' rel='noopener' "
                    f"title='{tip}&#10;打开 {esc(s['path'])}'>{inner}</a></li>")
        if s.get("path"):
            return (f"<li class='s {sevc[s['status']]}'><button type='button' data-p='{unc(s['path'])}' onclick='op(this)' "
                    f"title='{tip}&#10;复制路径：{unc(s['path'])}'>{inner}</button></li>")
        return f"<li class='s {sevc[s['status']]}' title='{tip}'>{inner}</li>"

    def why_item(i):
        sn = f"<code>{esc(i['sn'])}</code>" if i["sn"] else ""
        model = f"<span class='mute'>{esc(i['model'])}</span>" if i["model"] else ""
        return f"<li>{sn}{model}{esc(i['why'])}</li>"

    def note(s):
        entries = s.get("items") or []
        items = "".join(why_item(i) for i in entries)
        if items and s["name"] == "NI 网站":
            detail = f"<details class='ni-issues'><summary>查看 {len(entries)} 条详情</summary><ul class='why'>{items}</ul></details>"
        else:
            detail = f"<ul class='why'>{items}</ul>" if items else ""
        return f"<li><b>{esc(s['name'])}</b>{esc(s['msg'])}{detail}</li>"

    mail_log = M.read_log()
    mail_last = M.latest_by_job(mail_log)

    def mail_bar(c):
        key = M.job_key(c)
        if not key:
            return ""
        last, open_ = mail_last.get(key), bool(M.problems(c))
        times = sum(1 for e in mail_log if e["oss"] == key and e.get("sent"))
        rec = ""
        if last and last.get("sent"):
            rec = f"<span class='sent'>✓ 已发送 {esc(last['sent'][5:16].replace('T', ' '))} → {esc('、'.join(last['to']) or '未填收件人')}</span>"
            if times > 1:
                rec += f"<span class='mute'>共发过 {times} 次</span>"
            if open_ and last.get("digest") != M.digest(c):
                rec += "<span class='chg'>发送后问题有变化</span>"
        elif last:
            rec = f"<span class='mute'>草稿 {esc(last['created'][5:16].replace('T', ' '))} 已生成，还没发出</span>"
        btn = ""
        if open_:
            label = "、".join(M.owner_names(c.get("who")))
            btn = (f"<a class='mailbtn' href='csc-mail:{key}' onclick='mailed()' "
                   f"title='生成 Outlook 草稿：问题明细 + 卡片截图，抄送我'>✉ 发给 {esc(label or '负责人')}</a>")
        return f"<div class='mailbar'>{btn}{rec}</div>" if btn or rec else ""

    def check_item(c):
        by = {s["name"]: s for s in c["steps"]}
        order = STEP_ORDER + [n for n in by if n not in STEP_ORDER]  # older runs used other names
        steps = "".join(chip(by.get(n)) for n in order if n in by or n in STEP_ORDER)
        notes = "".join(note(s) for s in c["steps"] if s["status"] in ("fail", "warn") and s["msg"])
        when = short(" ~ ".join(filter(None, [c.get("start"), c.get("end")])))
        v = verdict[c["status"]]
        if c["status"] == "wait":
            v += f" · {c['ready_on'][5:]} 起检查" if c.get("ready_on") else " · 未填结束日期"
        v_html = (f"<button type='button' class='v {sevc[c['status']]}' data-p='{unc(c['path'])}' onclick='op(this)' "
                  f"title='复制路径：{unc(c['path'])}'>{v} ›</button>"
                  if c.get("path") else f"<em class='v {sevc[c['status']]}'>{v}</em>")
        return (f"<article class='ck' data-mail='{esc(M.job_key(c))}'><header><i class='dot {sevc[c['status']]}'></i><strong>{esc(c['customer'])}</strong>"
                f"<span class='mute'>{esc(' · '.join(filter(None, [c.get('who'), when, c['oss']])))}</span>{v_html}</header>"
                f"<ol class='steps'>{steps}</ol>{f'<ul class=notes>{notes}</ul>' if notes else ''}{mail_bar(c)}</article>")

    check_body = ("<p class='empty'>按 onsite checklist 逐项核对：OSS 编号 → 服务器文件夹 → 01 发货清单 → CK-001 版本 → 02 DUT 清单 → FM-002 / FM-003 版本"
                  " → 03 标准核查（before / during / after 至少 3 份）"
                  " → 04 温湿度 → 05 证书齐全 → 06 校准数据 → SharePoint 归档 → NI 网站（证书 SN 和校准日期能在 sine.ni.com 查到）。"
                  "表单版本按 Global 模板的修订记录核对：只有任务开始时新版已生效、却还在用旧版才提醒。"
                  "结束 5 天后仍缺的才提醒，之前算准备中；fail 的板卡不出证书，不算缺。点状态或步骤会复制文件夹路径，Win+R 粘贴回车即可打开。</p>"
                  + "".join(check_item(c) for c in checks)) if checks else \
        "<p class='empty'>还没有检查结果。运行 scripts/check_onsite.py 生成。</p>"

    qso_checked = qso.get("checked_at")
    qso_when = f"{qso_checked.astimezone():%Y-%m-%d %H:%M}" if qso_checked else "尚未运行"
    qso_body = (f"<p class='empty'>检查时间：{esc(qso_when)}。从当前 FY 排班中筛选 Qing 负责的 OSS，读取 02 DUT 清单 SN；"
                "在 SLA_2026.xlsx 的 Raw data_without formulas 表中，只有 Service Type 包含 Onsite 且 SO Number 非空才算已创 SO。"
                f"已检查 {qso.get('total_sns', 0)} 个唯一 SN，其中 {qso.get('with_onsite_so', 0)} 个找到 Onsite SO，"
                f"{len(qmissing)} 个未找到，{len(qunverified)} 项未能核实。")
    if qso.get("status") == "error" or qso.get("run_status") not in (None, "completed"):
        qso_body += f" 检查异常：{esc(qso.get('message') or qso.get('run_status') or '数据源尚不可用')}。"
    qso_body += "</p>"
    qso_body += (table(qmissing, [("SN", "sn", 0), ("OSS", "oss", 0), ("客户", "customer", 0),
                                  ("型号", "model", 0), ("DUT 状态", "dut_status", 0)], lambda r: "r")
                 if qmissing else "<p class='empty'>没有发现漏创 Onsite SO 的 SN。</p>")
    if qunverified:
        qso_body += "<p class='empty'>以下排班无法核实，不计入漏创数量：</p><ul class='q'>" + "".join(
            f"<li>{esc(x.get('oss') or 'OSS 未填')} · {esc(x.get('customer', ''))}：{esc(x.get('reason', ''))}</li>"
            for x in qunverified) + "</ul>"

    allow = summary.get("allowance", [])
    per = {}
    for r in allow:
        t = per.setdefault(r["who"], {"oss": 0, "days": 0})
        t["oss"] += 1
        t["days"] += r["days"]
    pick = "".join(f"<button type='button' class='pk' data-w='{esc(w)}' onclick='pw(this)' aria-pressed='false'>"
                   f"<b>{esc(w)}</b><small>{t['days']} 天 · {t['oss']} 个 OSS</small></button>" for w, t in sorted(per.items()))
    arows = "".join(
        f"<tr data-who='{esc(r['who'])}'><td>{esc(r['who'])}</td><td>{esc(r['oss'])}</td><td>{esc(r['customer'])}</td>"
        f"<td>{esc(r['sec'])}</td><td>{esc(r['when'])}</td><td class='n'>{r['cal'] or ''}</td>"
        f"<td>{esc(r['hol'])}</td><td>{esc(r['overlap'])}</td><td class='n'><b>{r['days']}</b></td></tr>"
        for r in allow)
    allow_body = (f"<p class='empty'>已完成和进行中的现场任务，按开始到结束的自然日计算（含周末，进行中的算到今天），扣除法定节假日（调休的休息日不扣）；"
                  f"同一个人同一天在两个 OSS 里只算一次，算在后开始的 OSS。选一个人查看他每个 OSS 的补贴天数。</p>"
                  f"<div class='pks' role='group' aria-label='选择员工'><button type='button' class='pk' data-w='' onclick='pw(this)' aria-pressed='true'>"
                  f"<b>全部</b><small>{sum(t['days'] for t in per.values())} 天</small></button>{pick}</div>"
                  "<style id='pwcss'></style><div class='scroll'><table id='t-allow'><thead><tr><th>员工</th><th>OSS</th><th>客户</th><th>状态</th>"
                  "<th>出差日期</th><th class='n'>自然日</th><th>扣除的法定假日</th><th>重叠</th><th class='n'>补贴天数</th></tr></thead>"
                  f"<tbody>{arows}</tbody></table></div>") if allow else "<p class='empty'>没有已完成或进行中的现场任务。</p>"

    chg = summary.get("onsite_changes") or {"since": None, "items": []}
    citems, prev_key = chg["items"], None
    crow = []
    for x in citems:
        key = (x["at"], x["oss"], x["customer"])
        first = key != prev_key
        prev_key = key
        ts = f"{x['at']:%m-%d %H:%M}" if first else ""
        crow.append(f"<tr class='{'m' if x['money'] else ''}{' g1' if first else ''}'><td>{ts}</td>"
                    f"<td>{esc(x['oss']) if first else ''}</td><td>{esc(x['customer']) if first else ''}</td><td>{esc(x['field'])}</td>"
                    f"<td><del>{esc(x['old'])}</del></td><td>{esc(x['new'])}</td></tr>")
    since = f"{chg['since']:%Y-%m-%d %H:%M}" if chg["since"] else "下次刷新"
    week_ago = datetime.now().astimezone() - timedelta(days=7)
    recent = [x for x in citems if x["at"] >= week_ago]
    rmoney = sum(x["money"] for x in recent)
    change_foot = (f"<button class='link' onclick=\"go('d-change','')\">排班变更：近 7 天 {len(recent)} 处</button>"
                   + (f" · <span class='red'>{rmoney} 处影响补贴</span>" if rmoney else ""))
    change_body = (f"<p class='empty'>从 {since} 开始存档 01 CSC Cal Onsite record。每次刷新都和上一次的内容对比，列出改过的字段（插入行、行号变化不算改动）。"
                   "这里只能看出改了什么、在哪次刷新时发现；要知道是谁改的，请在 Excel 里打开“版本历史”。"
                   "<b class='red'>红色</b>表示已完成或进行中任务的人员、日期被改，会影响出差补贴。</p>"
                   + (f"<div class='scroll'><table id='t-change'><thead><tr><th>发现时间</th><th>OSS</th><th>客户</th><th>字段</th><th>原来</th><th>现在</th></tr></thead>"
                      f"<tbody>{''.join(crow)}</tbody></table></div>" if citems else "<p class='empty'>还没有发现改动。</p>"))

    so_tab = [{k: r.get(k, "") for k in ("SO#", "SR#", "Customer", "Part Number", "SN", "Assigned Tech", "Service Status",
                                         "Receipt Date", "Status Age", "Status Comment", "Notes")} for r in so_rows]
    so_body = ("<p class='empty'>APEX Global RMA Backlog → Location SHANGHAI → 114. CSC Onsite Open Order。列表为空表示所有 onsite SO 都已关闭。"
               f"<a class='link' href='{esc(SO_URL)}' target='_blank' rel='noopener'>打开 APEX ›</a></p>"
               + (table(so_tab, [("SO#", "SO#", 0), ("客户", "Customer", 0), ("SN", "SN", 0), ("料号", "Part Number", 0),
                                 ("技术员", "Assigned Tech", 0), ("状态", "Service Status", 0), ("收货", "Receipt Date", 0),
                                 ("状态天数", "Status Age", 0), ("状态备注", "Status Comment", 0), ("SR#", "SR#", 0), ("Notes", "Notes", 0)],
                        lambda r: "o") if so_tab else
                  "<p class='empty'>" + (f"{so_checked.astimezone():%Y-%m-%d %H:%M} 查询：没有未关闭的 onsite SO。" if so_checked
                                         else "还没有抓取过。运行 scripts/collect_onsite_so.py --fetch。") + "</p>"))

    def safety_body(records):
        if not snapshot:
            return "<p class='empty'>尚无 Cority 数据，请刷新并完成登录。</p>"
        rows = [{"kind": item[0], "description": " · ".join(item[1:])} for item in records]
        return table(rows, [("类型", "kind", 0), ("任务内容", "description", 0)], lambda _: "n")

    details = "".join([
        det("d-safety-open", "安全：未完成任务", len(incomplete) if snapshot else "—", safety_body(incomplete)),
        det("d-safety-done", "安全：已完成任务", len(complete) if snapshot else "—", safety_body(complete)),
        det("d-int", "内部设备待办", len(internal),
            "<div class='tools'><span id='chip'></span><button class='link' onclick='cols()' id='colbtn'>显示全部列</button>"
            "<button class='link' onclick='csv()'>导出 CSV</button></div>" + table(internal, int_cols, sec_int, "t-int")),
        det("d-onsite", "现场校准排班", len(onsite), table(onsite, [("状态", "sec", 0), ("谁", "who", 0), ("时间", "when", 0), ("客户", "customer", 0),
            ("省份", "province", 0), ("板卡类型 × 数量", "boards", 0), ("OSS", "oss", 0), ("备注", "memo", 0)],
            lambda r: {"进行中": "g", "已确认排期": "b"}.get(r["sec"], "n"))),
        det("d-check", "现场收尾检查", f"{ck_fail + ck_warn} / {len(checks)}", check_body),
        det("d-qing-so", "Qing 漏创 Onsite SO", f"{len(qmissing)} 个", qso_body),
        det("d-so", "未关 Onsite SO", len(so_rows), so_body),
        det("d-allow", "出差补贴", f"{sum(r['days'] for r in allow)} 天", allow_body),
        det("d-change", "排班变更记录", f"近 7 天 {len(recent)} 处", change_body),
        det("d-cust", "客户板卡任务", len(cust), table(cust, [("任务键", "key", 0), ("型号", "model", 0), ("SN", "sn", 0), ("料号", "pn", 0), ("客户", "customer", 0), ("状态", "status", 0),
            ("TAT(工作日)", "tat_s", 0), ("DTG(天)", "dtg_s", 0), ("Dock", "dock", 0), ("到期", "due_s", 0)],
            lambda r: "r" if r["state"] == "overdue" else "o", "t-cust")),
        det("d-matrix", "Matrix 停机", len(mdown), table(mdown, [("Booking Class", "bc", 0), ("PN", "pn", 0), ("Down ratio", "ratio", 0),
            ("开始", "start", 0), ("结束", "end", 0), ("原因", "reason", 0), ("备注", "note", 0)],
            lambda r: {"overdue": "r", "expired": "n"}.get(r["state"], "o"))),
        det("d-sched", f"未来 {horizon} 天送校排期", f"{len(summary['schedule'])} 周",
            "<div class='scroll'><table><thead><tr><th>周（周一起）</th><th>国内</th><th>海外</th><th>设备 ID</th></tr></thead>"
            f"<tbody>{sched}</tbody></table></div>" + ("" if sched else "<p class='empty'>未来没有需要送校的设备。</p>")),
        det("d-quality", "数据体检", q_issues, f"<ul class='q'>{qual}</ul>"),
    ])
    devjson = json.dumps(summary.get("devices", []), ensure_ascii=False).replace("</", "<\\/")
    cal_years = [r["dock"].year for r in cust if r.get("dock")] + [loc.year]
    off, work = china_calendar(min(cal_years), loc.year + 1)  # +1: the page stays open across New Year
    caljson = json.dumps({"off": sorted(d.isoformat() for d in off), "work": sorted(d.isoformat() for d in work)})
    doc = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CSC 校准看板</title>
<style>
:root{{--bg:#f5f5f7;--card:#fff;--ink:#1d1d1f;--ink2:#6e6e73;--sep:rgba(60,60,67,.14);--fill:rgba(120,120,128,.08);
--blue:#0071e3;--r:#ff3b30;--o:#ff9500;--g:#34c759;--b:#007aff;--n:#c7c7cc;color-scheme:light dark}}
@media (prefers-color-scheme:dark){{:root{{--bg:#000;--card:#1c1c1e;--ink:#f5f5f7;--ink2:#98989d;--sep:rgba(84,84,88,.5);
--fill:rgba(120,120,128,.18);--blue:#2997ff;--r:#ff453a;--o:#ff9f0a;--g:#30d158;--b:#0a84ff;--n:#48484a}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.47 -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Segoe UI","Microsoft YaHei UI",sans-serif;
-webkit-font-smoothing:antialiased;font-variant-numeric:tabular-nums}}
main{{max-width:1440px;margin:0 auto;padding:56px 24px 96px}}
button{{font:inherit;color:inherit;background:none;border:0;cursor:pointer}}
:focus-visible{{outline:3px solid var(--blue);outline-offset:2px;border-radius:8px}}
.eyebrow{{display:flex;justify-content:space-between;align-items:center;color:var(--ink2);font-size:14px;font-weight:500}}
.refresh-info{{margin:8px 0 0;font-size:13px;color:var(--ink2)}}
.refresh-info strong{{color:var(--ink)}}.refresh-info .warning{{color:var(--r)}}
.source-times{{display:flex;flex-wrap:wrap;gap:2px 16px;margin-top:3px;font-size:12px}}
h1{{font-size:clamp(32px,5vw,48px);line-height:1.08;letter-spacing:-.015em;font-weight:700;margin:8px 0 12px}}
.lede{{font-size:21px;line-height:1.38;color:var(--ink2);margin:0 0 40px;max-width:720px}}
.link{{color:var(--blue);font-size:14px;padding:4px 0}}.link:hover{{text-decoration:underline}}
.grid{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:20px}}
.card{{background:var(--card);border-radius:18px;padding:20px 20px 8px;box-shadow:0 1px 2px rgba(0,0,0,.04)}}
.card h2{{font-size:13px;font-weight:600;color:var(--ink2);margin:0 0 6px;letter-spacing:.02em}}
.row{{display:flex;align-items:center;gap:12px;width:100%;min-height:52px;padding:8px 4px;border-top:1px solid var(--sep);text-align:left;border-radius:0}}
.row:first-of-type{{border-top:0}}.row:hover{{background:var(--fill)}}
.row .lbl{{flex:1;display:flex;flex-direction:column;font-size:16px}}.row small{{font-size:12px;color:var(--ink2)}}
.row b{{font-size:22px;font-weight:600}}.row em{{font-style:normal;color:var(--n);font-size:20px}}
.dot{{display:inline-block;width:9px;height:9px;border-radius:50%;flex:none;background:var(--n)}}
.dot.r{{background:var(--r)}}.dot.o{{background:var(--o)}}.dot.g{{background:var(--g)}}.dot.b{{background:var(--b)}}
.next{{padding:4px 4px 14px;border-bottom:1px solid var(--sep)}}.next span{{font-size:12px;color:var(--ink2)}}
.next strong{{display:block;font-size:22px;font-weight:600;letter-spacing:-.01em;margin:2px 0}}.next p{{margin:0;font-size:14px}}.mute{{color:var(--ink2)}}
.next+.row{{border-top:0}}
.foot{{color:var(--ink2);font-size:13px;margin:14px 4px 0}}
.more{{margin:64px 0 12px;display:flex;align-items:baseline;justify-content:space-between;gap:16px;flex-wrap:wrap}}
.more h2{{font-size:28px;letter-spacing:-.01em;margin:0}}
input{{font:inherit;padding:8px 14px;border-radius:10px;border:0;background:var(--fill);color:var(--ink);width:280px}}
details{{background:var(--card);border-radius:14px;margin:10px 0;overflow:hidden}}
summary{{list-style:none;display:flex;align-items:center;gap:10px;padding:16px 20px;cursor:pointer;font-size:17px;font-weight:600}}
summary::-webkit-details-marker{{display:none}}summary span{{flex:1}}summary b{{font-weight:500;color:var(--ink2)}}
summary::after{{content:"›";color:var(--n);font-size:22px;transition:transform .2s}}details[open] > summary::after{{transform:rotate(90deg)}}
.tools{{display:flex;gap:20px;justify-content:flex-end;align-items:center;padding:0 20px 8px}}#chip{{margin-right:auto;font-size:13px;color:var(--ink2)}}
.scroll{{overflow-x:auto;padding:0 8px 12px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}
th{{text-align:left;font-weight:500;color:var(--ink2);padding:8px 12px;border-bottom:1px solid var(--sep);white-space:nowrap;position:sticky;top:0;background:var(--card)}}
td{{padding:9px 12px;border-bottom:1px solid var(--sep);vertical-align:top}}tr:last-child td{{border-bottom:0}}
td:first-child{{white-space:nowrap}}td .dot{{margin-right:8px}}tbody tr:hover{{background:var(--fill)}}
table:not(.all) .x{{display:none}}
.empty,.q{{color:var(--ink2);padding:0 20px 16px;margin:0}}.q li{{margin:4px 0 4px 18px}}
@media (max-width:1200px){{.grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}}}
@media (max-width:860px){{.grid{{grid-template-columns:1fr}}main{{padding-top:32px}}.lede{{font-size:18px}}input{{width:100%}}}}
.find{{margin:-16px 0 32px}}.find input{{width:100%;max-width:560px;padding:12px 16px;font-size:17px;border-radius:12px;background:var(--card);box-shadow:0 1px 2px rgba(0,0,0,.06)}}
#dres{{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:16px;margin-top:16px}}#dres:empty{{display:none}}
.dev{{background:var(--card);border-radius:18px;padding:18px 20px}}.dev h3{{margin:0;font-size:22px;letter-spacing:-.01em}}
.dev .st{{display:flex;align-items:center;gap:8px;font-size:14px;margin:4px 0 12px}}
.dev dl{{display:grid;grid-template-columns:auto 1fr;gap:4px 14px;margin:0;font-size:13px}}.dev dt{{color:var(--ink2)}}.dev dd{{margin:0;word-break:break-word}}
.hint{{color:var(--ink2);font-size:14px;padding:4px 2px}}
.ck{{padding:14px 20px;border-top:1px solid var(--sep)}}.ck header{{display:flex;align-items:center;gap:10px;flex-wrap:wrap}}
.ck strong{{font-size:16px}}.ck .mute{{font-size:13px;flex:1}}.v{{font-style:normal;font-size:13px;font-weight:600}}
.v.r{{color:var(--r)}}.v.o{{color:var(--o)}}.v.g{{color:var(--g)}}.v.n{{color:var(--ink2)}}
.steps{{list-style:none;display:grid;grid-template-columns:repeat(auto-fill,minmax(94px,1fr));gap:5px;margin:10px 0 0;padding:0}}
.s{{display:grid;grid-template-columns:16px 1fr;column-gap:5px;align-items:center;min-width:0;padding:6px 5px;border-radius:10px;font-size:13px;background:var(--fill)}}
.s span,.s small{{grid-column:2;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.s i{{grid-row:1/3;width:16px;height:16px;border-radius:50%;display:grid;place-items:center;font-style:normal;font-size:11px;font-weight:700;color:#fff;background:var(--n)}}
.s.x{{background:none;box-shadow:inset 0 0 0 1px var(--sep)}}
.s.g i{{background:var(--g)}}.s.o i{{background:var(--o)}}.s.r i{{background:var(--r)}}
.s.r{{background:color-mix(in srgb,var(--r) 12%,transparent)}}.s.o{{background:color-mix(in srgb,var(--o) 14%,transparent)}}
.s small{{color:var(--ink2);font-size:12px}}
.s:has(button),.s:has(a){{display:block;padding:0}}.s button,.s a{{all:unset;box-sizing:border-box;width:100%;display:grid;grid-template-columns:16px 1fr;column-gap:5px;align-items:center;padding:6px 5px;border-radius:10px;cursor:pointer;color:inherit}}.s:has(button):hover,.s:has(a):hover{{box-shadow:inset 0 0 0 1px var(--sep)}}
button.v{{all:unset;font-size:13px;font-weight:600;cursor:pointer}}button.v:hover{{text-decoration:underline}}
.s button:focus-visible,.s a:focus-visible,button.v:focus-visible{{outline:2px solid var(--b);outline-offset:3px}}
.why{{list-style:none;margin:4px 0 6px;padding:0 0 0 14px;border-left:2px solid var(--sep);color:var(--ink2)}}.why li{{margin:2px 0}}
.why code{{font:600 12px ui-monospace,Consolas,monospace;color:var(--ink);margin-right:8px}}.why .mute{{margin-right:8px}}
.ni-issues{{margin:4px 0 6px;background:none;border-radius:0}}
.ni-issues > summary{{display:inline-flex;padding:2px 0;gap:6px;color:var(--blue);font-size:13px;font-weight:500}}
.ni-issues > summary::after{{font-size:16px}}
.ni-issues > summary:focus-visible{{outline:2px solid var(--b);outline-offset:3px}}
#toast{{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);max-width:90vw;padding:10px 16px;border-radius:12px;background:rgba(29,29,31,.92);color:#fff;font-size:13px;opacity:0;pointer-events:none;transition:opacity .2s;word-break:break-all}}#toast.on{{opacity:1}}
.notes{{margin:8px 0 0;padding:0 0 0 2px;list-style:none;font-size:13px}}.notes li{{margin:3px 0}}.notes b{{font-weight:600;margin-right:8px}}
.mailbar{{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;margin-top:10px;font-size:13px}}
.mailbtn{{color:#fff;background:var(--blue);border-radius:980px;padding:5px 14px;text-decoration:none;font-weight:600}}.mailbtn:hover{{opacity:.85}}
.mailbar .sent{{color:var(--g);font-weight:600}}.mailbar .chg{{color:var(--o);font-weight:600}}.mailbar .mute{{flex:none}}
.pks{{display:flex;flex-wrap:wrap;gap:8px;padding:0 20px 14px}}.pk{{display:flex;flex-direction:column;align-items:flex-start;padding:8px 14px;border-radius:12px;background:var(--fill);text-align:left}}
.pk b{{font-size:15px;font-weight:600}}.pk small{{font-size:12px;color:var(--ink2)}}.pk:hover{{box-shadow:inset 0 0 0 1px var(--sep)}}
.pk[aria-pressed=true]{{background:var(--blue);color:#fff}}.pk[aria-pressed=true] small{{color:rgba(255,255,255,.85)}}
th.n,td.n{{text-align:right;white-space:nowrap}}
.red{{color:var(--r);font-weight:600}}#t-change tr.g1 td{{border-top:1px solid var(--sep)}}#t-change td{{border-bottom:0}}
.tat{{white-space:nowrap}}
#t-change del{{color:var(--ink2)}}#t-change tr.m td:nth-child(n+4){{color:var(--r)}}#t-change tr.m del{{color:color-mix(in srgb,var(--r) 60%,transparent)}}
@media (prefers-reduced-motion:reduce){{*{{transition:none!important;scroll-behavior:auto!important}}}}
</style>
<main data-gen="{loc:%Y%m%d%H%M%S}" data-refresh-run="{esc(run_id, quote=True)}">
<div class="eyebrow"><span>看板生成：{loc:%Y-%m-%d %H:%M}</span><span><a class="link" href="csc-refresh:run" onclick="rf()" id="rfb">刷新数据</a> · <a class="link" href="logs.html">运行日志</a> · <button class="link" id="lang" data-noi18n>English</button> · <button class="link" onclick="copySum()" id="cp">复制摘要</button></span></div>
<div class="refresh-info"><strong id="refresh-state" aria-live="polite">刷新状态未知 · 当前显示已生成数据</strong>
<div class="source-times"><span>最近入库（文件未变可能较早）：</span>{''.join(source_text)}</div></div>
<iframe id="refresh-monitor" title="刷新状态监视" hidden></iframe>
<h1>{esc(title)}</h1>
<p class="lede">{esc(''.join(lede))}</p>
<div class="find"><input id="dq" type="search" placeholder="查找仪表：输入设备 ID、SN 或型号（按 / 聚焦）" oninput="find()" aria-label="按设备 ID 查找仪表" autocomplete="off">
<div id="dres" aria-live="polite"></div></div>
<div class="grid">
<section class="card"><h2>设备维护</h2>{dev_card}<p class="foot">共 {summary['active']} 台在管设备 · <button class="link" onclick="go('d-sched','')">{horizon} 天送校排期</button></p></section>
<section class="card"><h2>现场校准</h2>{site_card}<p class="foot"><button class="link" onclick="go('d-allow','')">出差补贴：按员工查看每个 OSS 的天数</button><br>{change_foot}</p></section>
<section class="card"><h2>实验室校准</h2>{biz_card}<p class="foot"><button class="link" onclick="go('d-quality','')">数据体检：{q_issues} 项待修正</button></p></section>
<section class="card"><h2>安全 KPI</h2>{safety_card}<p class="foot"><a class="link" href="{esc(collect_safety.URL, quote=True)}" target="_blank" rel="noopener">打开 Cority My Tasks</a><br>{esc(safety_note)}</p></section>
</div>
<div class="more"><h2>明细</h2><input id="q" type="search" placeholder="搜索 SN、设备 ID、客户、vendor" oninput="f()" aria-label="搜索明细"></div>
{details}
</main>
<div id="toast" role="status" aria-live="polite"></div>
<script>
function updateTat(){{
const CAL={caljson},OFF=new Set(CAL.off),WORK=new Set(CAL.work);
const now=new Date(),today=Date.UTC(now.getFullYear(),now.getMonth(),now.getDate());
document.querySelectorAll('#t-cust td.tat').forEach(cell=>{{
const dock=cell.dataset.dock;
if(!dock){{cell.textContent='未填';cell.classList.remove('red');return}}
const parts=dock.split('-').map(Number),start=Date.UTC(parts[0],parts[1]-1,parts[2]);
if(start>today){{cell.textContent='日期异常';cell.classList.remove('red');return}}
let days=0;
for(let t=start+86400000;t<=today;t+=86400000){{
const d=new Date(t),iso=d.toISOString().slice(0,10),wd=d.getUTCDay();
if(WORK.has(iso)||(wd>0&&wd<6&&!OFF.has(iso)))days++
}}
cell.textContent=days>3?days+' · 预警':String(days);
cell.classList.toggle('red',days>3);
}})}}
updateTat();setInterval(updateTat,60000);
function op(el){{const p=el.dataset.p,t=document.getElementById('toast');
const done=()=>{{t.textContent='已复制：'+p+'  —  Win+R 或资源管理器地址栏粘贴，回车打开';t.classList.add('on');clearTimeout(op.h);op.h=setTimeout(()=>t.classList.remove('on'),4000)}};
const fb=()=>{{const a=document.createElement('textarea');a.value=p;document.body.append(a);a.select();document.execCommand('copy');a.remove();done()}};
navigator.clipboard?navigator.clipboard.writeText(p).then(done,fb):fb()}}
function say(m,ms){{const t=document.getElementById('toast');t.textContent=m;t.classList.add('on');clearTimeout(op.h);if(ms)op.h=setTimeout(()=>t.classList.remove('on'),ms)}}
function mailed(){{say('正在生成 Outlook 草稿（约 10 秒）。检查后点发送；发出后会自动记录，刷新本页即可看到。首次使用需先运行 scripts\\\\install_refresh.ps1',8000)}}
const monitor=document.getElementById('refresh-monitor'),stateEl=document.getElementById('refresh-state');
const pageRun=document.querySelector('main').dataset.refreshRun;let currentStatus=null,pendingRefresh=null,lastStatus=0,ignoredId=null,ignoreFirst=false;
const failedNames={{customer_apex:'客户 APEX',internal_apex:'内部 APEX',onsite_so:'现场 SO',standards:'标准清单',
matrix:'Matrix',onsite:'现场排班',onsite_check:'现场检查',qing_so_check:'Qing 检查',mail_sync:'邮件同步',report:'看板生成'}};
function showRefresh(text,warning){{if(stateEl.textContent!==text)stateEl.textContent=text;stateEl.classList.toggle('warning',warning)}}
function rf(){{
if(currentStatus&&currentStatus.state==='running')return;
pendingRefresh={{id:currentStatus?currentStatus.id:null,at:Date.now()}};
ignoredId=null;ignoreFirst=false;
showRefresh('正在启动刷新 · 当前显示上次数据',true)
}}
addEventListener('message',e=>{{
const s=e.data;if(e.source!==monitor.contentWindow||!s||s.channel!=='csc-refresh-status'||!s.id)return;
lastStatus=Date.now();
if(pendingRefresh&&pendingRefresh.id===null&&s.state!=='running'){{pendingRefresh.id=s.id;return}}
if(pendingRefresh&&s.id===pendingRefresh.id)return;
if(ignoreFirst){{ignoredId=s.id;ignoreFirst=false;return}}
if(ignoredId&&s.id===ignoredId)return;
ignoredId=null;
pendingRefresh=null;currentStatus=s;
if(s.state==='running'){{
const age=Date.now()-Date.parse(s.started);
showRefresh(!Number.isFinite(age)||age < -300000||age>3600000?'刷新状态未确认 · 请检查运行日志':'正在刷新 · 当前显示上次数据',true);return
}}
if(s.generated&&s.id!==pageRun){{
const key='csc-reloaded-'+s.id;
if(!sessionStorage.getItem(key)){{sessionStorage.setItem(key,'1');location.reload();return}}
showRefresh('刷新结果与当前看板不一致 · 请手动刷新或检查日志',true);return
}}
const at=s.finished?new Date(s.finished).toLocaleString('zh-CN',{{hour12:false}}):'时间未知';
if(s.state==='success'&&s.generated)showRefresh('最近刷新完成：'+at,false);
else if(s.state==='partial'&&s.generated)showRefresh('部分刷新：'+at+' · 未重新采集 APEX',true);
else if(s.state==='unknown')showRefresh('尚无完整刷新结果 · 请参考各来源入库时间',true);
else showRefresh('刷新未完成 · 当前数据可能过期 · '+(s.failed||[]).map(x=>failedNames[x]||x).join('、'),true)
}});
function pollRefresh(){{
if(pendingRefresh&&Date.now()-pendingRefresh.at>30000){{
ignoredId=pendingRefresh.id;ignoreFirst=ignoredId===null;pendingRefresh=null;
showRefresh('未检测到刷新启动 · 当前显示上次数据',true)
}}
if(lastStatus&&Date.now()-lastStatus>20000)showRefresh('刷新状态未确认 · 当前显示已生成数据',true);
monitor.src='refresh-status.html?t='+Date.now()
}}
pollRefresh();setInterval(pollRefresh,5000);
const DEV={devjson};
function find(){{const q=document.getElementById('dq').value.trim().toLowerCase(),out=document.getElementById('dres');out.textContent='';if(!q)return;
const id=DEV.filter(d=>d.id.toLowerCase()===q),part=DEV.filter(d=>d.id.toLowerCase()!==q&&(d.id+' '+d.f.map(x=>x[1]).join(' ')).toLowerCase().includes(q));
const hits=id.concat(part.sort((a,b)=>a.id.toLowerCase().includes(q)?-1:b.id.toLowerCase().includes(q)?1:0));
if(!hits.length){{const p=document.createElement('p');p.className='hint';p.textContent='没有找到 “'+q+'”。Standards List 里没有这个 ID、SN 或型号。';out.append(p);return}}
hits.slice(0,12).forEach(d=>{{const c=document.createElement('article');c.className='dev';const h=document.createElement('h3');h.textContent=d.id||'（无 ID）';
const s=document.createElement('div');s.className='st';const i=document.createElement('i');i.className='dot '+d.sev;s.append(i,d.state);
const dl=document.createElement('dl');d.f.forEach(([k,v])=>{{const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=k;dd.textContent=v;dl.append(dt,dd)}});
c.append(h,s,dl);out.append(c)}});
if(hits.length>12){{const p=document.createElement('p');p.className='hint';p.textContent='还有 '+(hits.length-12)+' 台匹配，请输入更完整的 ID。';out.append(p)}}}}
addEventListener('keydown',e=>{{if(e.key==='/'&&document.activeElement.tagName!=='INPUT'){{e.preventDefault();document.getElementById('dq').focus()}}}});
let tf='';const names={{sendNow:'立即送检',chase:'超期未回','book,bookOs':'临期',track:'在途'}};
function f(){{const q=document.getElementById('q').value.toLowerCase();
document.querySelectorAll('tbody tr').forEach(r=>{{const t=r.dataset.task||'';
const ok=!tf||!t||tf.split(',').includes(t);r.hidden=!(ok&&r.textContent.toLowerCase().includes(q))}});
if(q)document.querySelectorAll('details[id]').forEach(d=>d.open=!!d.querySelector('tbody tr:not([hidden])'));
document.getElementById('chip').innerHTML=tf?'只看：'+names[tf]+' · <button class="link" onclick="go(\\'d-int\\',\\'\\')">显示全部</button>':''}}
function go(id,t){{tf=t;const d=document.getElementById(id);d.open=true;f();d.scrollIntoView({{behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth',block:'start'}})}}
function pw(b){{document.querySelectorAll('.pk').forEach(x=>x.setAttribute('aria-pressed',x===b));const w=b.dataset.w;
document.getElementById('pwcss').textContent=w?'#t-allow tbody tr:not([data-who="'+CSS.escape(w)+'"]){{display:none}}':''}}
function cols(){{const t=document.getElementById('t-int');t.classList.toggle('all');
document.getElementById('colbtn').textContent=t.classList.contains('all')?'收起次要列':'显示全部列'}}
function csv(){{const rows=[...document.querySelectorAll('#t-int tr')].filter(r=>!r.hidden).map(r=>[...r.children].map(c=>'"'+c.textContent.replace(/"/g,'""')+'"').join(','));
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\\ufeff'+rows.join('\\r\\n')],{{type:'text/csv'}}));
a.download='internal-devices-{loc:%Y%m%d}.csv';a.click()}}
function copySum(){{const s=T({json.dumps(share, ensure_ascii=False)});const b=document.getElementById('cp');
const ok=()=>{{b.textContent='已复制';setTimeout(()=>b.textContent='复制摘要',1500)}};
if(navigator.clipboard)navigator.clipboard.writeText(s).then(ok,()=>prompt(T('复制摘要'),s));else prompt(T('复制摘要'),s)}}
</script>{i18n.script()}</html>"""
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         suffix=".tmp", delete=False) as out:
            temp = Path(out.name)
            out.write(doc)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=L.ROOT / ".local" / "reports")
    ap.add_argument("--window-days", type=int, default=30, help="warning window for overseas devices and customer tasks")
    ap.add_argument("--domestic-days", type=int, default=15)
    ap.add_argument("--horizon-days", type=int, default=90)
    a = ap.parse_args()
    L.load_env()
    a.out.mkdir(parents=True, exist_ok=True)
    import psycopg
    with psycopg.connect() as conn:
        now, cust, internal, matrix, summary, quality = build(conn, a.window_days, a.domestic_days, a.horizon_days)
        summary["onsite"] = load_onsite(conn)
        summary["onsite_check"] = load_onsite_check(conn)
        summary["qing_so"] = load_qing_so_check(conn)
        summary["allowance"] = load_allowance(conn, date.today())
        summary["onsite_changes"] = load_onsite_changes(conn)
        summary["onsite_so"] = load_open(conn)
        summary["source_times"] = load_source_times(conn)
        try:
            summary["safety"] = collect_safety.load_state()
        except (OSError, ValueError, json.JSONDecodeError) as e:
            print(f"Cority state could not be loaded: {e}", file=sys.stderr)
            summary["safety"] = {"last_attempt": {"ok": False}}
        try:
            import findings
            check_history = findings.load_history(conn, datetime.now() - timedelta(days=366))
        except Exception as e:  # the log page must never block the dashboard
            print(f"check history not loaded: {e}", file=sys.stderr)
            check_history = []
        try:
            workload_data = workload.load(conn, now.astimezone().date())
        except (psycopg.Error, ValueError, TypeError) as e:
            print(f"monthly workload could not be loaded: {e}", file=sys.stderr)
            conn.rollback()
            workload_data = {"available": False, "sources": {}, "rows": []}
        if workload_data["available"]:
            try:
                workload.attach_actuals(conn, workload_data, now.astimezone().date())
            except (psycopg.Error, ValueError, TypeError, OSError) as e:
                print(f"onsite actual quantities could not be loaded: {e}", file=sys.stderr)
                conn.rollback()
        try:
            workload_data["inlab"] = load_inlab_workload(conn, now.astimezone().date())
        except (psycopg.Error, ValueError, TypeError, OverflowError) as e:
            print(f"Inlab workload could not be loaded: {e}", file=sys.stderr)
            conn.rollback()
            workload_data["inlab"] = {"available": False, "rows": []}
    stamp = now.astimezone().strftime("%Y%m%d")
    write_xlsx(a.out / f"calibration-report-{stamp}.xlsx", now, cust, internal, matrix)
    write_html(a.out / "dashboard.html", now, cust, internal, matrix, summary, quality, a.window_days, a.domestic_days, a.horizon_days)
    try:
        import runlog
        runlog.write_logs(a.out, M.read_log(), checks=check_history, workload_data=workload_data)
    except Exception as e:  # the log page must never block the dashboard
        print(f"logs.html not written: {e}", file=sys.stderr)
    print(f"customer={len(cust)} internal={len(internal)} matrix_down={sum(r['state'] == 'overdue' for r in matrix)} -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
