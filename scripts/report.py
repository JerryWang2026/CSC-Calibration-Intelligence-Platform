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
SELECT DISTINCT ON (c.device_asset_id)
       d.id_value AS device_id,
       (SELECT string_agg(DISTINCT s.id_value, ',') FROM asset_identifier s WHERE s.asset_id = c.device_asset_id AND s.id_type='sn') AS sn,
       p.attributes->>'Model' AS model, p.attributes->>'Description' AS descr,
       COALESCE(p.attributes->>'Status', p.attributes->>'Active or Deactive') AS status,
       c.calibration_date, c.interval_months, c.calibration_due,
       COALESCE(p.attributes->>'Station At', p.attributes->>'Station_at') AS station
FROM internal_cal_record c
JOIN internal_device_profile p ON p.asset_id = c.device_asset_id
JOIN asset_identifier d ON d.asset_id = c.device_asset_id AND d.id_type = 'device_id'
ORDER BY c.device_asset_id, c.calibration_date DESC NULLS LAST, c.id DESC
"""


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
        internal = []
        for dev, sn, model, descr, status, cdate, interval, due, station in cur.fetchall():
            # confirmed: only Active devices owned by Services Lab (matched on 'Station At')
            if (status or "").strip().lower() != "active" or not (station or "").strip().lower().startswith("services lab"):
                continue
            state = "unknown" if due is None else "overdue" if due < today else "due soon" if due <= today + timedelta(days=window) else "ok"
            if state == "ok":
                continue
            internal.append(dict(dev=dev, sn=sn, model=model, descr=descr, status=status, cdate=cdate, interval=interval, due=due, state=state))
        internal.sort(key=lambda r: (r["due"] is None, r["due"]))
        cur.execute("SELECT booking_class, pn, down_ratio, downtime_start, downtime_end, reason, note, standards_info "
                    "FROM matrix_status WHERE ingestion_run_id = (SELECT max(ingestion_run_id) FROM matrix_status) "
                    "ORDER BY is_down DESC, down_ratio DESC NULLS LAST, downtime_end NULLS LAST, row_number")
        matrix = [dict(bc=bc, pn=pn, ratio=ratio, start=s, end=e, reason=reason, note=note, info=info,
                       state="overdue" if ratio == 100 else "due soon" if ratio and ratio > 0 else "ok")
                  for bc, pn, ratio, s, e, reason, note, info in cur.fetchall()]
    return now, cust, internal, matrix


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
    ws2.append(["Device ID", "SN", "Model", "Description", "Status", "Last cal date", "Interval (mo)", "Due", "State"])
    for r in internal:
        ws2.append([r["dev"], r["sn"], r["model"], r["descr"], r["status"], r["cdate"], r["interval"], r["due"], r["state"]])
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
    for sheet, col in ((ws, 8), (ws2, 9)):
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


def write_html(path: Path, now, cust, internal, matrix, window):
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
tr.overdue{{background:#f8cbad}}tr.due-soon{{background:#ffe699}}.k{{display:inline-block;margin-right:24px}}
input{{padding:6px;width:320px}}</style>
<h1>CSC 校准看板</h1><p>生成时间 {now.astimezone():%Y-%m-%d %H:%M}（默认规则，规则引擎未接入；临近窗口 {window} 天未确认）</p>
<p><input id="q" placeholder="按 SN / SO / 设备 ID 过滤…" oninput="f()"></p>
<h2>客户板卡任务（{len(cust)}，逾期 {count(cust, 'overdue')}）</h2>
{table(cust, [("任务键", "key"), ("SN", "sn"), ("料号", "pn"), ("状态", "status"), ("DTG(天)", "dtg_s"), ("Dock", "dock"), ("到期", "due_s"), ("判定", "state")])}
<h2>内部设备（{len(internal)}，逾期 {count(internal, 'overdue')}，临近 {count(internal, 'due soon')}）</h2>
{table(internal, [("设备 ID", "dev"), ("SN", "sn"), ("型号", "model"), ("描述", "descr"), ("状态", "status"), ("上次校准", "cdate"), ("周期(月)", "interval"), ("到期", "due"), ("判定", "state")])}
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
        now, cust, internal, matrix = build(conn, a.window_days)
    stamp = now.astimezone().strftime("%Y%m%d")
    write_xlsx(a.out / f"calibration-report-{stamp}.xlsx", now, cust, internal, matrix)
    write_html(a.out / "dashboard.html", now, cust, internal, matrix, a.window_days)
    print(f"customer={len(cust)} internal={len(internal)} matrix_down={sum(r['state'] == 'overdue' for r in matrix)} -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
