"""Daily report + dashboard from the database: Excel (.xlsx) and a static HTML page.

  python scripts/report.py [--out DIR] [--window-days 30]
Default rules (placeholder until the rule engine exists; window is NOT yet confirmed by the user):
  customer task: due = observation time + DTG days (DTG unrounded); overdue when due < now.
  internal device: due = latest calibration_due; overdue when < today; 'due soon' within --window-days.
"""
import argparse
import html
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402

SHANGHAI_ORG = "CSC"  # Shanghai rows carry Org=CSC in the APEX export (inferred from SO 5816163; the live fetch also filters Location=SHANGHAI)

CUSTOMER_SQL = """
SELECT DISTINCT ON (o.task_id)
       sl.key_kind, sl.source_task_key, sn.id_value AS sn, p.attributes->>'Part Number' AS pn,
       o.service_status, o.dtg_days, o.dock_date, o.observed_at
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
JOIN LATERAL (SELECT content FROM source_record_version WHERE raw_source_record_id = rr.id ORDER BY id DESC LIMIT 1) v ON true
"""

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


def classify(c: dict, today: date, window: int):
    """Returns (task key or None, due, send date, days text)."""
    due, sent = to_day(c.get("Due")), to_day(c.get("Send Date"))
    oversea = bool(L.clean(c.get("Oversea Vendor")))
    if sent is None and due is not None and due < today:
        key = "sendNow"
    elif sent is None and due is not None and (due - today).days <= window:
        key = "bookOs" if oversea else "book"
    elif sent is not None and due is not None and due < today:
        key = "chase"
    elif sent is not None:
        key = "track"
    else:
        key = None
    return key, due, sent, oversea


def build(conn, window: int):
    now = datetime.now(timezone.utc)
    today = date.today()
    cust = []
    with conn.cursor() as cur:
        cur.execute(CUSTOMER_SQL, (SHANGHAI_ORG,))
        for kind, key, sn, pn, status, dtg, dock, obs in cur.fetchall():
            due = obs + timedelta(days=float(dtg)) if dtg is not None else None
            state = "unknown" if due is None else "overdue" if due < now else "open"
            cust.append(dict(key=f"{kind}:{key}", sn=sn, pn=pn, status=status, dtg=dtg, dock=dock, due=due, state=state))
        cust.sort(key=lambda r: (r["due"] is None, r["due"]))
        # only items that need action: overdue or due within the window (plus undeterminable ones)
        cust = [r for r in cust if r["due"] is None or r["due"] <= now + timedelta(days=window)]
        cur.execute(INTERNAL_SQL)
        internal, summary, quality = [], {k: 0 for k in TASKS} | {"none": 0, "active": 0}, {"active_blank": [], "missing_due": []}
        for (c,) in cur.fetchall():
            dev = L.clean(c.get("ID"))
            status = L.clean(c.get("Active or Deactive"))
            if not status:
                quality["active_blank"].append(dev)  # status not filled in the sheet: not counted, reported for follow-up
                continue
            if status.lower() != "active":
                continue
            summary["active"] += 1
            key, due, sent, oversea = classify(c, today, window)
            if due is None:
                quality["missing_due"].append(dev)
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
                level=level, dev=dev, sn=L.clean(c.get("SN")), model=L.clean(c.get("Model")), descr=L.clean(c.get("Description")),
                type=L.clean(c.get("Type")), vendor=L.clean(c.get("Cal Vendor")), oversea=L.clean(c.get("Oversea Vendor")),
                mat=L.clean(c.get("MAT Status"))[:10], cdate=to_day(c.get("Cal Date")), interval=L.clean(c.get("CI")),
                due=due, sent=sent, sent_days=(today - sent).days if sent else None, rel=rel, task=label,
                station=L.clean(c.get("Station_at")), cards=L.clean(c.get("Support cards")), saving=L.clean(c.get("Saving in 2027?")),
                projection=L.clean(c.get("Projection")), eol=L.clean(c.get("EOL")),
                comments=L.clean(c.get("Comments")), state=state))
        internal.sort(key=lambda r: (r["level"], r["due"] is None, r["due"] or date.max))
        cur.execute("SELECT booking_class, pn, down_ratio, downtime_start, downtime_end, reason, note, standards_info "
                    "FROM matrix_status WHERE ingestion_run_id = (SELECT max(ingestion_run_id) FROM matrix_status) "
                    "ORDER BY is_down DESC, down_ratio DESC NULLS LAST, downtime_end NULLS LAST, row_number")
        matrix = [dict(bc=bc, pn=pn, ratio=ratio, start=s, end=e, reason=reason, note=note, info=info,
                       state="overdue" if ratio == 100 else "due soon" if ratio and ratio > 0 else "ok")
                  for bc, pn, ratio, s, e, reason, note, info in cur.fetchall()]
    return now, cust, internal, matrix, summary, quality


def write_xlsx(path: Path, now, cust, internal, matrix):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Customer tasks"
    ws.append(["Task key", "SN", "Part number", "Status", "DTG (days)", "Dock date", "Due (obs+DTG)", "State"])
    for r in cust:
        ws.append([r["key"], r["sn"], r["pn"], r["status"], float(r["dtg"]) if r["dtg"] is not None else None, r["dock"],
                   r["due"].astimezone().replace(tzinfo=None) if r["due"] else None, r["state"]])
    ws2 = wb.create_sheet("Internal devices")
    ws2.append(["Task", "Device ID", "SN", "Model", "Description", "Type", "Cal vendor", "Oversea vendor", "Last cal date", "Interval (mo)",
                "Due", "Send date", "Days sent", "Relative", "MAT status", "Station", "Support cards", "Saving 2027", "Projection", "EOL", "Comments", "State"])
    for r in internal:
        ws2.append([r["task"], r["dev"], r["sn"], r["model"], r["descr"], r["type"], r["vendor"], r["oversea"], r["cdate"], r["interval"],
                    r["due"], r["sent"], r["sent_days"], r["rel"], r["mat"], r["station"], r["cards"], r["saving"], r["projection"], r["eol"], r["comments"], r["state"]])
    red = PatternFill("solid", fgColor="F8CBAD")
    amber = PatternFill("solid", fgColor="FFE699")
    ws3 = wb.create_sheet("Matrix down")
    ws3.append(["Booking class", "PN", "Down ratio", "Downtime start", "Downtime end", "Reason", "Note", "State"])
    for r in matrix:
        if r["state"] != "ok":
            ws3.append([r["bc"], r["pn"], float(r["ratio"]), r["start"], r["end"], r["reason"], r["note"], "down" if r["state"] == "overdue" else "partial"])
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


def write_html(path: Path, now, cust, internal, matrix, summary, quality, window):
    def table(rows, cols):
        head = "".join(f"<th>{html.escape(h)}</th>" for h, _ in cols)
        body = "".join(
            f"<tr class='{r['state'].replace(' ', '-')}'>" + "".join(f"<td>{html.escape(str(r[k]) if r[k] is not None else '')}</td>" for _, k in cols) + "</tr>"
            for r in rows)
        return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"

    def count(rows, s):
        return sum(1 for r in rows if r["state"] == s)

    for r in cust:
        r["due_s"] = r["due"].astimezone().strftime("%Y-%m-%d %H:%M") if r["due"] else ""
        r["dtg_s"] = f"{r['dtg']}" if r["dtg"] is not None else ""
    mdown = [r for r in matrix if r["state"] != "ok"]
    ndown = sum(r["state"] == "overdue" for r in matrix)
    doc = f"""<!doctype html><html lang="zh"><meta charset="utf-8"><title>CSC 校准看板</title>
<style>body{{font:14px system-ui;margin:24px}}table{{border-collapse:collapse;width:100%;margin:8px 0 28px}}
th,td{{border:1px solid #ddd;padding:4px 8px;text-align:left}}th{{background:#f3f3f3;position:sticky;top:0}}
tr.overdue{{background:#f8cbad}}tr.due-soon{{background:#ffe699}}tr.track{{background:#dde9f7}}.k{{display:inline-block;margin-right:24px}}
.kpis{{display:flex;gap:12px;flex-wrap:wrap;margin:12px 0}}.kpi{{border:1px solid #ddd;border-radius:6px;padding:8px 16px;min-width:110px}}
.kpi b{{display:block;font-size:26px}}.kpi.r{{background:#f8cbad}}.kpi.y{{background:#ffe699}}.kpi.b{{background:#dde9f7}}
input{{padding:6px;width:320px}}</style>
<h1>CSC 校准看板</h1><p>生成时间 {now.astimezone():%Y-%m-%d %H:%M}（默认规则，规则引擎未接入；临近窗口 {window} 天未确认）</p>
<p><input id="q" placeholder="按 SN / SO / 设备 ID / vendor 过滤…" oninput="f()"></p>
<div class="kpis">
<div class="kpi"><b>{summary['active']}</b>在管设备 (Active)</div>
<div class="kpi r"><b>{summary['sendNow']}</b>立即送检</div>
<div class="kpi r"><b>{summary['chase']}</b>催办(超期未返回)</div>
<div class="kpi y"><b>{summary['book'] + summary['bookOs']}</b>{window} 天内临期(待锁档期)</div>
<div class="kpi b"><b>{summary['track']}</b>在途跟踪</div>
<div class="kpi"><b>{summary['none']}</b>无需动作</div>
<div class="kpi r"><b>{ndown}</b>Matrix 停机</div></div>
<h2>客户板卡任务（{len(cust)}，逾期 {count(cust, 'overdue')}）</h2>
{table(cust, [("任务键", "key"), ("SN", "sn"), ("料号", "pn"), ("状态", "status"), ("DTG(天)", "dtg_s"), ("Dock", "dock"), ("到期", "due_s"), ("判定", "state")])}
<h2>内部设备 · 待办（{len(internal)}）</h2>
{table(internal, [("动作", "task"), ("设备 ID", "dev"), ("SN", "sn"), ("型号", "model"), ("描述", "descr"), ("Cal vendor", "vendor"), ("海外", "oversea"), ("上次校准", "cdate"), ("到期", "due"), ("送校日期", "sent"), ("已送(天)", "sent_days"), ("相对到期", "rel"), ("MAT", "mat"), ("Station", "station"), ("Support cards", "cards"), ("2027省钱", "saving"), ("Projection", "projection"), ("EOL", "eol"), ("备注", "comments")])}
<p style="color:#666">数据体检：Active 栏为空 {len(quality['active_blank'])} 条（ID {', '.join(quality['active_blank']) or '无'}，未计入）；Active 设备缺到期日 {len(quality['missing_due'])} 条（{', '.join(quality['missing_due']) or '无'}）。</p>
<h2>Matrix 停机（完全停机 100：{ndown}，部分停机：{len(mdown) - ndown}，共 {len(matrix)} 行）</h2>
{table(mdown, [("Booking Class", "bc"), ("PN", "pn"), ("Down ratio", "ratio"), ("开始", "start"), ("结束", "end"), ("原因", "reason"), ("备注", "note")])}
<script>function f(){{const q=document.getElementById('q').value.toLowerCase();
document.querySelectorAll('tbody tr').forEach(r=>r.style.display=r.innerText.toLowerCase().includes(q)?'':'none')}}</script></html>"""
    path.write_text(doc, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=L.ROOT / ".local" / "reports")
    ap.add_argument("--window-days", type=int, default=30)
    a = ap.parse_args()
    L.load_env()
    a.out.mkdir(parents=True, exist_ok=True)
    import psycopg
    with psycopg.connect() as conn:
        now, cust, internal, matrix, summary, quality = build(conn, a.window_days)
    stamp = now.astimezone().strftime("%Y%m%d")
    write_xlsx(a.out / f"calibration-report-{stamp}.xlsx", now, cust, internal, matrix)
    write_html(a.out / "dashboard.html", now, cust, internal, matrix, summary, quality, a.window_days)
    print(f"customer={len(cust)} internal={len(internal)} matrix_down={sum(r['state'] == 'overdue' for r in matrix)} -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
