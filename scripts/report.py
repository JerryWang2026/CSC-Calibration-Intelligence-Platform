"""Daily report + dashboard from the database: Excel (.xlsx) and a static HTML page.

  python scripts/report.py [--out DIR] [--window-days 30]
Default rules (placeholder until the rule engine exists; window is NOT yet confirmed by the user):
  customer task: due = observation time + DTG days (DTG unrounded); overdue when due < now.
  internal device: due = latest calibration_due; overdue when < today; 'due soon' within --window-days.
"""
import argparse
import html
import json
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

ONSITE_SQL = INTERNAL_SQL.replace("'standards_list'", "'onsite_record'").replace("'standards:%%'", "'onsite:%%'")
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


def classify(c: dict, today: date, window: int, domestic_days: int = 15):
    """Returns (task key or None, due, send date, oversea). Domestic devices warn at domestic_days, overseas at window."""
    due, sent = to_day(c.get("Due")), to_day(c.get("Send Date"))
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


def build(conn, window: int, domestic_days: int = 15, horizon: int = 90):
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
        internal, summary = [], {k: 0 for k in TASKS} | {"none": 0, "active": 0}
        quality = {"active_blank": [], "missing_due": [], "missing_id": 0, "dup_id": [], "bad_date": [], "sent_no_due": [], "sent_future": []}
        weeks: dict = {}
        seen: dict = {}
        for (c,) in cur.fetchall():
            dev = L.clean(c.get("ID"))
            status = L.clean(c.get("Active or Deactive"))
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
                mat=L.clean(c.get("MAT Status"))[:10], cdate=to_day(c.get("Cal Date")), interval=L.clean(c.get("CI")),
                due=due, sent=sent, sent_days=(today - sent).days if sent else None, rel=rel, task=label,
                station=L.clean(c.get("Station_at")), cards=L.clean(c.get("Support cards")), saving=L.clean(c.get("Saving in 2027?")),
                projection=L.clean(c.get("Projection")), eol=L.clean(c.get("EOL")),
                comments=L.clean(c.get("Comments")), state=state))
        internal.sort(key=lambda r: (r["level"], r["due"] is None, r["due"] or date.max))
        quality["dup_id"] = sorted(k for k, n in seen.items() if n > 1)
        summary["schedule"] = sorted(weeks.items())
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


def write_html(path: Path, now, cust, internal, matrix, summary, quality, window, domestic=15, horizon=90):
    def table(rows, cols):
        head = "".join(f"<th>{html.escape(h)}</th>" for h, _ in cols)
        body = "".join(
            f"<tr class='{r['state'].replace(' ', '-')} t-{r.get('tk', '')}' data-task='{r.get('tk', '')}'>" + "".join(f"<td>{html.escape(str(r[k]) if r[k] is not None else '')}</td>" for _, k in cols) + "</tr>"
            for r in rows)
        return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"

    def count(rows, s):
        return sum(1 for r in rows if r["state"] == s)

    for r in cust:
        r["due_s"] = r["due"].astimezone().strftime("%Y-%m-%d %H:%M") if r["due"] else ""
        r["dtg_s"] = f"{r['dtg']}" if r["dtg"] is not None else ""
    onsite = summary.get("onsite", [])
    mdown = [dict(r, tk="matrix") for r in matrix if r["state"] != "ok"]
    sched_rows = "".join(
        f"<tr><td>{wk:%Y-%m-%d}</td><td>{w['dom']}</td><td>{w['os']}</td><td>{html.escape(', '.join(w['ids']))}</td></tr>"
        for wk, w in summary["schedule"]) or "<tr><td colspan=4>无</td></tr>"
    share = (f"CSC 校准看板 {now.astimezone():%Y-%m-%d}｜Active {summary['active']}｜立即送检 {summary['sendNow']}｜催办 {summary['chase']}"
             f"｜临期 {summary['book'] + summary['bookOs']}（国内{domestic}天/海外{window}天）｜在途 {summary['track']}｜Matrix 停机 "
             f"{sum(r['state'] == 'overdue' for r in matrix)}｜客户任务 {len(cust)}｜现场待办 {len(summary.get('onsite', []))}")
    ndown = sum(r["state"] == "overdue" for r in matrix)
    on_cnt = {s: sum(1 for r in onsite if r["sec"] == s) for s in ("进行中", "已确认排期", "待排期", "潜在需求")}
    nxt = next((r for r in onsite if r["sec"] in ("进行中", "已确认排期") and r["start"] != "9999"), None)
    nxt_s = f"最近：{nxt['who']} {nxt['when'].split(' ~ ')[0]} {nxt['customer']}" if nxt else "暂无已排日期的现场任务"
    nodate = sum(1 for r in onsite if r["start"] == "9999")
    first_wk = summary["schedule"][0] if summary["schedule"] else None
    wk_s = f"最早一周 {first_wk[0]:%m-%d}（国内 {first_wk[1]['dom']}/海外 {first_wk[1]['os']}）" if first_wk else "无"
    biz_sum = [
        f"客户板卡：{len(cust)} 条待处理，其中逾期 {count(cust, 'overdue')}" if cust else "客户板卡：无待处理",
        f"Matrix：{ndown} 个板卡类别完全停机" if ndown else "Matrix：无完全停机",
        f"现场校准：进行中 {on_cnt['进行中']}、已确认 {on_cnt['已确认排期']}、待排期 {on_cnt['待排期']}；{nxt_s}" + (f"；{nodate} 条还没填日期" if nodate else ""),
    ]
    dev_sum = [
        f"紧急：{summary['sendNow']} 台该送未送，{summary['chase']} 台送出后超期未返回" if summary["sendNow"] or summary["chase"] else "紧急：无",
        f"临期：{summary['book'] + summary['bookOs']} 台（国内 {domestic} 天 / 海外 {window} 天内）；在途 {summary['track']} 台",
        f"未来 {horizon} 天共 {len(summary['schedule'])} 周有送校需求，{wk_s}",
        f"数据体检：{len(quality['active_blank'])} 条 Active 为空，{len(quality['missing_due'])} 条缺到期日，{len(quality['bad_date'])} 处日期异常",
    ]
    li = lambda xs: "".join(f"<li>{html.escape(x)}</li>" for x in xs)
    doc = f"""<!doctype html><html lang="zh"><meta charset="utf-8"><title>CSC 校准看板</title>
<style>body{{font:14px system-ui;margin:24px}}table{{border-collapse:collapse;width:100%;margin:8px 0 28px}}
th,td{{border:1px solid #ddd;padding:4px 8px;text-align:left}}th{{background:#f3f3f3;position:sticky;top:0}}
tr.overdue{{background:#f8cbad}}tr.due-soon{{background:#ffe699}}tr.track{{background:#dde9f7}}.k{{display:inline-block;margin-right:24px}}
.kpis{{display:flex;gap:12px;flex-wrap:wrap;margin:12px 0}}.kpi{{border:1px solid #ddd;border-radius:6px;padding:8px 16px;min-width:110px}}
.kpi b{{display:block;font-size:26px}}.kpi{{cursor:pointer;border-left:6px solid #bbb;transition:transform .1s}}.kpi:hover{{transform:translateY(-2px);box-shadow:0 2px 6px #0003}}
.kpi.sendNow,tr.t-sendNow{{background:#f4a6a0}}.kpi.sendNow{{border-left-color:#c0392b}}
.kpi.chase,tr.t-chase{{background:#f9c89b}}.kpi.chase{{border-left-color:#e67e22}}
.kpi.due,tr.t-book,tr.t-bookOs{{background:#fff0a8}}.kpi.due{{border-left-color:#d4ac0d}}
.kpi.track,tr.t-track{{background:#cfe2f7}}.kpi.track{{border-left-color:#2e86de}}
.kpi.none{{background:#d8f0d8;border-left-color:#27ae60;cursor:default}}
.kpi.matrix,tr.t-matrix{{background:#e3d2f2}}.kpi.matrix{{border-left-color:#8e44ad}}
.kpi.onsite,tr.t-onsite{{background:#d5f0ee}}.kpi.onsite{{border-left-color:#16a085}}
.kpi.all{{border-left-color:#555}}
h2{{scroll-margin-top:8px}}tr.hl{{outline:2px solid #333}}
h2.grp{{margin-top:32px;padding:8px 14px;color:#fff;border-radius:6px}}h2.biz{{background:#8e44ad}}h2.dev{{background:#2e6da4}}
h3{{margin:18px 0 4px}}h3[id]{{cursor:pointer}}ul.sum{{margin:8px 0;line-height:1.7;font-size:15px}}
input{{padding:6px;width:320px}}</style>
<h1>CSC 校准看板</h1><p>生成时间 {now.astimezone():%Y-%m-%d %H:%M}（默认规则，规则引擎未接入；临期窗口：国内 {domestic} 天 / 海外 {window} 天）</p>
<p><input id="q" placeholder="按 SN / SO / 设备 ID / vendor 过滤…" oninput="f()">
<button onclick="csv()">导出 CSV（内部设备待办）</button> <button onclick="copySum()">复制摘要</button> <span id="msg"></span></p>
<h2 class="grp biz">业务 · 客户板卡 / Matrix / 现场校准</h2>
<ul class="sum">{li(biz_sum)}</ul>
<div class="kpis">
<div class="kpi all" onclick="go('sec-cust','')"><b>{len(cust)}</b>客户板卡任务</div>
<div class="kpi onsite" onclick="go('sec-onsite','')"><b>{len(onsite)}</b>现场校准待办</div>
<div class="kpi matrix" onclick="go('sec-matrix','')"><b>{ndown}</b>Matrix 停机</div></div>
<h3 id="sec-onsite">现场校准排班（未完成 {len(onsite)}）</h3>
{table(onsite, [("状态", "sec"), ("谁", "who"), ("时间", "when"), ("客户", "customer"), ("省份", "province"), ("板卡类型 × 数量", "boards"), ("OSS", "oss"), ("备注", "memo")])}
<h3 id="sec-cust">客户板卡任务（{len(cust)}，逾期 {count(cust, 'overdue')}）</h3>
{table(cust, [("任务键", "key"), ("SN", "sn"), ("料号", "pn"), ("状态", "status"), ("DTG(天)", "dtg_s"), ("Dock", "dock"), ("到期", "due_s"), ("判定", "state")])}
<h3 id="sec-matrix">Matrix 停机（完全停机 100：{ndown}，部分停机：{len(mdown) - ndown}，共 {len(matrix)} 行）</h3>
{table(mdown, [("Booking Class", "bc"), ("PN", "pn"), ("Down ratio", "ratio"), ("开始", "start"), ("结束", "end"), ("原因", "reason"), ("备注", "note")])}
<h2 class="grp dev">设备维护 · 内部设备（Standards List）</h2>
<ul class="sum">{li(dev_sum)}</ul>
<div class="kpis">
<div class="kpi all" onclick="go('sec-int','')"><b>{summary['active']}</b>在管设备 (Active)</div>
<div class="kpi sendNow" onclick="go('sec-int','sendNow')"><b>{summary['sendNow']}</b>立即送检</div>
<div class="kpi chase" onclick="go('sec-int','chase')"><b>{summary['chase']}</b>催办(超期未返回)</div>
<div class="kpi due" onclick="go('sec-int','book,bookOs')"><b>{summary['book'] + summary['bookOs']}</b>临期(国内 {domestic} 天 / 海外 {window} 天)</div>
<div class="kpi track" onclick="go('sec-int','track')"><b>{summary['track']}</b>在途跟踪</div>
<div class="kpi none"><b>{summary['none']}</b>无需动作</div>
<div class="kpi all" onclick="go('sec-sched','')"><b>{len(summary['schedule'])}</b>排期周数</div></div>
<h3 id="sec-int">待办设备（{len(internal)}）</h3>
{table(internal, [("动作", "task"), ("设备 ID", "dev"), ("SN", "sn"), ("型号", "model"), ("描述", "descr"), ("Cal vendor", "vendor"), ("海外", "oversea"), ("上次校准", "cdate"), ("到期", "due"), ("送校日期", "sent"), ("已送(天)", "sent_days"), ("相对到期", "rel"), ("MAT", "mat"), ("Station", "station"), ("Support cards", "cards"), ("2027省钱", "saving"), ("Projection", "projection"), ("EOL", "eol"), ("备注", "comments")])}
<p style="color:#666">数据体检（Active 设备）：<br>
· Active 栏为空 {len(quality['active_blank'])} 条（{', '.join(quality['active_blank']) or '无'}，未计入）<br>
· 缺到期日 {len(quality['missing_due'])} 条（{', '.join(quality['missing_due']) or '无'}）<br>
· 缺设备 ID {quality['missing_id']} 条；重复 ID {len(quality['dup_id'])} 个（{', '.join(quality['dup_id']) or '无'}）<br>
· 日期格式异常 {len(quality['bad_date'])} 处（{', '.join(quality['bad_date']) or '无'}）；送校日期在未来 {len(quality['sent_future'])} 条（{', '.join(quality['sent_future']) or '无'}）</p>
<h3 id="sec-sched">未来 {horizon} 天送校排期（未送校，按到期周）</h3>
<table><thead><tr><th>周（周一起）</th><th>国内</th><th>海外</th><th>设备 ID</th></tr></thead><tbody>{sched_rows}</tbody></table>
<script>let tf='';
function tg(h,show){{const t=h.nextElementSibling;if(!t||t.tagName!=='TABLE')return;
const s=show===undefined?t.style.display==='none':show;t.style.display=s?'':'none';
h.dataset.t=h.dataset.t||h.textContent.replace(/^[▸▾] /,'');h.textContent=(s?'▾ ':'▸ ')+h.dataset.t}}
document.querySelectorAll('h3[id]').forEach(h=>{{tg(h,false);h.onclick=()=>tg(h)}});
function f(){{const q=document.getElementById('q').value.toLowerCase();
document.querySelectorAll('tbody tr').forEach(r=>{{const t=r.dataset.task||'';
const okTask=!tf||!t||t==='matrix'||tf.split(',').includes(t);
r.style.display=okTask&&r.innerText.toLowerCase().includes(q)?'':'none'}})}}
function go(id,t){{tf=t;f();const e=document.getElementById(id);tg(e,true);e.scrollIntoView({{behavior:'smooth'}});
e.style.background='#ffffaa';setTimeout(()=>e.style.background='',1500);
document.getElementById('msg').textContent=t?'已筛选，再次点击「在管设备」可清除':''}}
function csv(){{const t=document.getElementById('sec-int').nextElementSibling;
const rows=[...t.querySelectorAll('tr')].filter(r=>r.style.display!=='none').map(r=>[...r.children].map(c=>'"'+c.innerText.replace(/"/g,'""')+'"').join(','));
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\\ufeff'+rows.join('\\r\\n')],{{type:'text/csv'}}));
a.download='internal-devices-{now.astimezone():%Y%m%d}.csv';a.click()}}
function copySum(){{const s={json.dumps(share, ensure_ascii=False)};const m=document.getElementById('msg');
const ok=()=>m.textContent='已复制';
if(navigator.clipboard)navigator.clipboard.writeText(s).then(ok,()=>{{prompt('复制摘要',s)}});else prompt('复制摘要',s)}}</script></html>"""
    path.write_text(doc, encoding="utf-8")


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
    stamp = now.astimezone().strftime("%Y%m%d")
    write_xlsx(a.out / f"calibration-report-{stamp}.xlsx", now, cust, internal, matrix)
    write_html(a.out / "dashboard.html", now, cust, internal, matrix, summary, quality, a.window_days, a.domestic_days, a.horizon_days)
    print(f"customer={len(cust)} internal={len(internal)} matrix_down={sum(r['state'] == 'overdue' for r in matrix)} -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
