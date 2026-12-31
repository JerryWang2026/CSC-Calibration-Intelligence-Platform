"""Run log page (.local/reports/logs.html): one timeline of every refresh run and every onsite mail in the past year.

Refresh runs come from main.py's .local/logs/run-*.log files, mails from .local/onsite_mail_log.json and
.local/logs/onsite_mail.log. Nothing is stored twice: the page is rebuilt from those files with the dashboard.
"""
import json
import re
import sys
from datetime import datetime, timedelta
from html import escape
from pathlib import Path

import i18n
import workload

LOG_DIR = Path(__file__).resolve().parent.parent / ".local" / "logs"
STEP_NAMES = {"customer_apex": "客户 APEX", "internal_apex": "内部 APEX", "onsite_so": "现场 SO", "standards": "标准清单",
              "matrix": "Matrix", "onsite": "现场排班", "onsite_check": "现场检查", "qing_so_check": "Qing 检查",
              "mail_sync": "邮件同步", "safety": "安全 KPI", "report": "看板生成"}
NOISE = ("Ignoring extra certs", "UserWarning: Data Validation", "warn(msg)")
CHECK_NAMES = {"onsite_check": "现场收尾", "qing_so_check": "Qing SO"}
LINE = re.compile(r"^(\d\d):(\d\d):(\d\d) (.*)$")
NAME = re.compile(r"run-(\d{8})-(\d{6})(?:-\d+)*\.log$")
METRICS = (("rows", "行"), ("records", "记录"), ("new_versions", "新增/变更"), ("unchanged", "不变"), ("new_tasks", "新任务"),
           ("missing", "缺"), ("marked_sent", "标记已发送"), ("synced", "同步到 SharePoint"), ("sync_errors", "同步失败"),
           ("errors", "错误"))


def esc(v) -> str:
    return escape("" if v is None else str(v), quote=True)


def read_lines(path: Path) -> list[str]:
    """Early runs wrote UTF-16 lines (PowerShell) between UTF-8 collector output: decode each line on its own."""
    data, out, i = path.read_bytes(), [], 0
    if data.startswith(b"\xff\xfe"):
        i = 2
    while i < len(data):
        if i + 1 < len(data) and data[i + 1] == 0 and data[i] != 0:
            end = data.find(b"\n\x00", i)
            end = len(data) if end < 0 else end + 2
            out.append(data[i:end].decode("utf-16-le", "replace"))
        else:
            end = data.find(b"\n", i)
            end = len(data) if end < 0 else end + 1
            out.append(data[i:end].decode("utf-8", "replace"))
        i = end
    return [s.lstrip("\ufeff").rstrip("\r\n") for s in out]


EXCEPTION = re.compile(r"^[\w.]*(?:Error|Exception|Exit)\b.*")
WRAPPER = ("+ ", "At ", "python.exe :", "- ", "Call log:")
EXIT_CODES = {"1073807364": "进程被终止（窗口被关闭或注销）", "3221225786": "进程被中断（Ctrl+C）"}


def step_summary(output: list[str], failed: bool = False) -> str:
    if failed:  # a traceback: the exception line explains it, not the PowerShell wrapper or call log around it
        hit = next((s.strip() for s in reversed(output) if EXCEPTION.match(s.strip())), "")
        if hit:
            return hit
    for line in reversed(output):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("skipped"):
            return "文件没变，跳过" if "unchanged" in str(d["skipped"]) else f"跳过：{d['skipped']}"
        parts = [f"{label} {d[k]}" for k, label in METRICS if isinstance(d.get(k), int) and (d[k] or k in ("records", "rows"))]
        if d.get("error"):
            parts.append(f"错误：{d['error']}")
        if d.get("message"):
            parts.append(str(d["message"]))
        return " · ".join(parts)
    return next((s.strip() for s in reversed(output) if s.strip() and not s.strip().startswith(WRAPPER)
                 and "FullyQualifiedErrorId" not in s and "CategoryInfo" not in s and "run_daily.ps1" not in s), "")


def parse_run(path: Path, now: datetime) -> dict | None:
    m = NAME.search(path.name)
    if not m:
        return None
    start = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    lines = [s for s in read_lines(path) if s.strip() and not any(n in s for n in NOISE)]
    run = {"id": path.stem, "start": start, "end": None, "trigger": "", "steps": [], "notes": [], "raw": lines, "state": ""}
    day, last, cur = start.date(), start, None
    for s in lines:
        t = LINE.match(s)
        if not t:
            if cur is not None:
                cur["output"].append(s)
            continue
        at = datetime.combine(day, datetime.min.time()).replace(hour=int(t[1]), minute=int(t[2]), second=int(t[3]))
        if at < last - timedelta(hours=1):  # ran past midnight
            day += timedelta(days=1)
            at += timedelta(days=1)
        last, msg = at, t[4]
        if msg.startswith("== "):
            cur = {"name": msg[3:].strip(), "start": at, "end": None, "state": "running", "error": "", "output": []}
            run["steps"].append(cur)
        elif msg.startswith(("ok: ", "FAILED: ")) and cur is not None:
            ok = msg.startswith("ok: ")
            parts = msg.split(": ", 2)  # 'FAILED: name: reason'; early runs logged no reason
            cur.update(end=at, state="ok" if ok else "fail", error="" if ok or len(parts) < 3 else parts[2])
            cur = None
        elif msg.startswith("SKIPPED: "):
            name = msg[9:].split(";")[0].strip()
            reason = msg.split(";", 1)[-1].strip()
            reason = "前面步骤出错，保留上一版看板" if "previous dashboard" in reason else reason
            run["steps"].append({"name": name, "start": at, "end": at, "state": "skip", "error": "", "output": [reason]})
        elif msg.startswith("done, failed steps:"):
            run["end"] = at
        elif msg.startswith("start: "):
            run["trigger"] = "manual" if "trigger=manual" in msg else "scheduled"
        else:
            run["notes"].append((at, msg))
            run["end"] = at if run["end"] is None and "already running" in msg else run["end"]
    if not run["trigger"]:  # logs before the trigger line: the scheduled task starts at 08:30
        run["trigger"] = "scheduled?" if start.hour == 8 and 29 <= start.minute <= 36 else "manual?"
    notes = " ".join(n for _, n in run["notes"])
    if "already running" in notes:
        run["state"] = "blocked"
    elif any(st["state"] == "fail" for st in run["steps"]) or "did not start" in notes:
        run["state"] = "fail"
    elif run["end"] is None:
        run["state"] = "running" if timedelta(0) <= now - last < timedelta(minutes=30) else "cut"
    else:
        run["state"] = "ok"
    for st in run["steps"]:
        st["summary"] = step_summary(st["output"], st["state"] == "fail")
        code = re.fullmatch(r"exit code (\d+)", st["error"])
        if code and code.group(1) in EXIT_CODES:
            st["error"] += f"：{EXIT_CODES[code.group(1)]}"
    return run


def load_runs(since: datetime, now: datetime, log_dir: Path = LOG_DIR) -> list[dict]:
    runs = []
    for p in log_dir.glob("run-*.log"):
        m = NAME.search(p.name)
        if m and datetime.strptime(m.group(1), "%Y%m%d") >= since.replace(hour=0, minute=0, second=0, microsecond=0):
            try:
                r = parse_run(p, now)
            except OSError:
                continue
            if r and r["start"] >= since:
                runs.append(r)
    return runs


def load_mail_events(since: datetime, entries: list[dict], log_dir: Path = LOG_DIR) -> list[dict]:
    out = []
    for e in entries:
        try:
            created = datetime.fromisoformat(e["created"])
        except (KeyError, ValueError):
            continue
        sent = datetime.fromisoformat(e["sent"]) if e.get("sent") else None
        if (sent or created) >= since:
            out.append({**e, "kind": "mail", "at": sent or created, "created": created, "sent": sent})
    f = log_dir / "onsite_mail.log"
    if f.exists():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                at = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if at >= since:
                out.append({"kind": "mailerr", "at": at, "msg": line[20:]})
    return out


def dur(a, b) -> str:
    if not a or not b:
        return ""
    s = int((b - a).total_seconds())
    return f"{s // 60}分{s % 60:02d}秒" if s >= 60 else f"{s}秒"


RUN_STATE = {"ok": ("g", "✓", "成功"), "fail": ("r", "✕", "失败"), "cut": ("o", "!", "未完成（中途中断）"),
             "running": ("b", "…", "正在运行"), "blocked": ("n", "–", "未启动：已有刷新在运行")}
STEP_STATE = {"ok": ("g", "✓"), "fail": ("r", "✕"), "skip": ("n", "–"), "running": ("o", "!")}
TRIGGER = {"scheduled": "每日自动", "manual": "手动", "scheduled?": "每日自动", "manual?": "手动"}


def item_text(it: dict) -> str:
    return " ".join(filter(None, [it.get("sn"), it.get("model")])) + ("：" if it.get("sn") or it.get("model") else "") + it.get("why", "")


def items_details(items: list[dict]) -> str:
    if not items:
        return ""
    lis = "".join(f"<li>{esc(item_text(it))}</li>" for it in items)
    return f"<details class='its'><summary>查看 {len(items)} 条明细</summary><ul>{lis}</ul></details>"


def issue_li(i: dict, cls: str) -> str:
    return (f"<li><i class='m {cls}'></i><b>{esc(i['item'])}</b> {esc(i['customer'])}"
            f"<span class='mute'> {esc(i['oss'])} · {esc(i['who'] or '未指派')}</span> — {esc(i['msg'])}"
            f"{items_details(i.get('items') or [])}</li>")


def check_block(cr: dict) -> str:
    name = CHECK_NAMES.get(cr["code"], cr["code"])
    head = f"<p class='ckhead'><b>{esc(name)}</b> <span class='mute'>{cr['at']:%H:%M:%S} 检查</span> "
    if cr["glitch"]:
        return (head + f"<span class='warn'>结果异常：{len(cr['problems'])} 个问题在下一次检查全部消失，"
                f"疑似服务器或网络短暂不可达，未计入问题记录</span></p>")
    jobs = len({i["job"] for i in cr["open"]})
    head += (f"未解决 {len(cr['open'])} 个（{jobs} 个任务）· 本次新增 <b class='err'>{len(cr['new'])}</b>"
             f" · 本次解决 <b class='ok'>{len(cr['resolved'])}</b></p>")
    if cr["baseline"] and cr["new"]:
        head += f"<p class='mute'>首次有记录的检查：当时已有 {len(cr['new'])} 个问题，不算本次新增。</p>"
        new = ""
    else:
        new = "".join(issue_li(i, "r" if i["status"] == "fail" else "o") for i in cr["new"])
    gone = "".join(issue_li(i, "g").replace("</li>", f" <span class='ok'>{esc(i['how'])}</span></li>", 1) if not i.get("items")
                   else issue_li(i, "g").replace("<details", f"<span class='ok'>{esc(i['how'])}</span><details", 1) for i in cr["resolved"])
    still = "".join(issue_li(i, "r" if i["status"] == "fail" else "o") for i in cr["open"] if i not in cr["new"])
    return (head + (f"<ul class='iss'>{new}</ul>" if new else "") + (f"<ul class='iss'>{gone}</ul>" if gone else "")
            + (f"<details class='raw'><summary>当时其余未解决的问题（{len(cr['open']) - len(cr['new'])}）</summary>"
               f"<ul class='iss'>{still}</ul></details>" if still else ""))


def check_counts(checks: list[dict]) -> str:
    real = [c for c in checks if not c["glitch"]]
    if not real:
        return " · 检查结果异常" if checks else ""
    new = sum(len(c["new"]) for c in real if not c["baseline"])
    gone = sum(len(c["resolved"]) for c in real)
    opened = sum(len(c["open"]) for c in real)
    return f" · 问题 新增 {new} / 解决 {gone} / 未解决 {opened}"


def run_item(r: dict) -> str:
    cls, mark, word = RUN_STATE[r["state"]]
    steps = r["steps"]
    checks = r.get("checks") or []
    failed = [STEP_NAMES.get(s["name"], s["name"]) for s in steps if s["state"] == "fail"]
    ok = sum(s["state"] == "ok" for s in steps)
    if failed:
        word = "失败：" + "、".join(failed)
    elif r["state"] == "ok":
        word = f"{ok}/{len(steps)} 步成功"
    rows = "".join(
        f"<tr><td><i class='m {STEP_STATE[s['state']][0]}'>{STEP_STATE[s['state']][1]}</i>{esc(STEP_NAMES.get(s['name'], s['name']))}"
        f"<span class='mute'> {esc(s['name'])}</span></td><td class='n'>{esc(dur(s['start'], s['end']))}</td>"
        f"<td>{'<b class=err>' + esc(s['error']) + '</b> ' if s['error'] else ''}{esc(s['summary'])}</td></tr>" for s in steps)
    notes = "".join(f"<li>{a:%H:%M:%S} {esc(n)}</li>" for a, n in r["notes"])
    trig = TRIGGER[r["trigger"]] + ("（按时间推断）" if r["trigger"].endswith("?") else "")
    text = " ".join([r["id"], word, trig] + [s["name"] + " " + STEP_NAMES.get(s["name"], "") + " " + s["error"] for s in steps]
                    + [f"{i['item']} {i['customer']} {i['oss']} {i['who']}" for c in checks for i in c["new"] + c["resolved"]])
    found = "".join(check_block(c) for c in checks)
    return (f"<details class='ev run' data-kind='run' data-bad='{int(cls in ('r', 'o'))}' data-text='{esc(text.lower())}'"
            f"{' open' if cls == 'r' else ''}><summary><i class='m {cls}'>{mark}</i><time>{r['start']:%H:%M}</time>"
            f"<span class='what'>刷新数据 · {esc(word)}</span><span class='mute'>{esc(trig)}"
            f"{' · ' + dur(r['start'], r['end']) if r['end'] else ''}{esc(check_counts(checks))}</span></summary>"
            f"<div class='body'>{'<ul class=notes>' + notes + '</ul>' if notes else ''}"
            f"{'<h4>检查发现</h4>' + found if found else ''}"
            f"{'<h4>步骤</h4><table><thead><tr><th>步骤</th><th class=n>耗时</th><th>结果</th></tr></thead><tbody>' + rows + '</tbody></table>' if rows else ''}"
            f"<details class='raw'><summary>查看完整日志（{len(r['raw'])} 行）· {esc(r['id'])}.log</summary>"
            f"<pre data-noi18n>{esc(chr(10).join(r['raw']))}</pre></details></div></details>")


def check_item(c: dict) -> str:
    """A check run outside a logged refresh (e.g. check_onsite.py run by hand)."""
    text = " ".join(f"{i['item']} {i['customer']} {i['oss']} {i['who']}" for i in c["new"] + c["resolved"])
    return (f"<details class='ev run' data-kind='run' data-bad='0' data-text='{esc(text.lower())}'><summary>"
            f"<i class='m b'>✓</i><time>{c['at']:%H:%M}</time><span class='what'>单独运行{esc(CHECK_NAMES.get(c['code'], c['code']))}检查</span>"
            f"<span class='mute'>{esc(check_counts([c]))[3:]}</span></summary><div class='body'>{check_block(c)}</div></details>")


def mail_item(e: dict) -> str:
    if e["kind"] == "mailerr":
        return (f"<div class='ev' data-kind='mail' data-bad='1' data-text='{esc(e['msg'].lower())}'><i class='m o'>!</i>"
                f"<time>{e['at']:%H:%M}</time><span class='what'>邮件问题</span><span class='mute'>{esc(e['msg'])}</span></div>")
    to = "、".join(e.get("to") or []) or "未填收件人"
    if e["sent"]:
        head, cls, mark = f"邮件已发送 → {to}", "g", "✉"
        tail = f"草稿 {e['created']:%m-%d %H:%M} 生成"
    else:
        head, cls, mark = f"邮件草稿未发出（收件人 {to}）", "n", "✉"
        tail = "关闭了草稿或还没发送"
    text = " ".join(str(e.get(k, "")) for k in ("oss", "customer", "who", "subject", "tag")) + " " + to
    return (f"<div class='ev' data-kind='mail' data-bad='0' data-text='{esc(text.lower())}'><i class='m {cls}'>{mark}</i>"
            f"<time>{e['at']:%H:%M}</time><span class='what'>{esc(head)}</span>"
            f"<span class='mute'>{esc(e.get('customer', ''))} · OSS-{esc(e.get('oss', ''))} · {esc(tail)}</span></div>")


WEEK = "一二三四五六日"


def attach_checks(runs: list[dict], checks: list[dict]) -> list[dict]:
    """Put each check run under the refresh run it ran in; return the ones that ran on their own."""
    alone = []
    for c in checks:
        r = next((r for r in runs if r["start"] <= c["at"] <= (r["end"] or r["start"] + timedelta(hours=2)) + timedelta(minutes=1)), None)
        if r is None:
            alone.append(c)
        else:
            r.setdefault("checks", []).append(c)
    return alone


def issue_rows(issues: list[dict]) -> str:
    rows = [{"check": i["check"], "item": i["item"], "customer": i["customer"], "oss": i["oss"], "who": i["who"] or "未指派",
             "status": i["worst"], "msg": i["msg"], "first": i["first"].isoformat(timespec="minutes"),
             "resolved": i["resolved"].isoformat(timespec="minutes") if i["resolved"] else None, "how": i["how"],
             "items": [item_text(it) for it in i.get("items") or []]}
            for i in issues]
    return json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")


def write_page(path: Path, now: datetime, runs: list[dict], mails: list[dict], days: int,
               checks: list[dict] | None = None, issues: list[dict] | None = None,
               workload_data: dict | None = None) -> None:
    alone = attach_checks(runs, checks or [])
    events = [("run", r["start"], r) for r in runs] + [("mail", e["at"], e) for e in mails] + [("check", c["at"], c) for c in alone]
    events.sort(key=lambda x: x[1], reverse=True)
    body, day = [], None
    for kind, at, e in events:
        if at.date() != day:
            if day is not None:
                body.append("</section>")
            day = at.date()
            body.append(f"<section class='day'><h3>{day:%Y-%m-%d} 星期{WEEK[day.weekday()]}</h3>")
        body.append(run_item(e) if kind == "run" else check_item(e) if kind == "check" else mail_item(e))
    if day is not None:
        body.append("</section>")
    issues = issues or []
    n_open = sum(i["resolved"] is None for i in issues)
    since_txt = f"{min(c['at'] for c in checks):%Y-%m-%d}" if checks else "—"
    n_ok = sum(r["state"] == "ok" for r in runs)
    n_bad = sum(r["state"] in ("fail", "cut") for r in runs)
    n_sent = sum(1 for e in mails if e["kind"] == "mail" and e["sent"])
    last = max(runs, key=lambda r: r["start"], default=None)
    last_txt = (f"最近一次刷新 {last['start']:%m-%d %H:%M}：{RUN_STATE[last['state']][2]}" if last else "还没有刷新记录")
    work = workload_data or {"available": False, "sources": {}, "rows": []}
    work = {**work, "inlab": work.get("inlab", {"available": False, "rows": []})}
    excel_link = ("<a class='link' href='monthly-workload.xlsx'>下载 Excel（所有月份和人员）</a>"
                  if work.get("excel_available") else
                  "<span class='warn'>Excel 导出暂不可用，请关闭 Excel 后刷新。</span>"
                  if work["available"] or work["inlab"]["available"] else "")
    doc = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>运行日志 · CSC 校准看板</title><style>
:root{{--bg:#f5f5f7;--card:#fff;--ink:#1d1d1f;--ink2:#6e6e73;--sep:rgba(60,60,67,.14);--fill:rgba(120,120,128,.08);
--g:#248a3d;--o:#c93400;--r:#d70015;--n:#8e8e93;--b:#0071e3}}
@media (prefers-color-scheme:dark){{:root{{--bg:#000;--card:#1c1c1e;--ink:#f5f5f7;--ink2:#98989d;--sep:rgba(84,84,88,.5);--fill:rgba(120,120,128,.2);
--g:#30d158;--o:#ff9f0a;--r:#ff453a;--b:#0a84ff}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.47 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei UI",sans-serif}}
main{{max-width:1080px;margin:0 auto;padding:40px 24px 96px}}a{{color:var(--b);text-decoration:none}}a:hover{{text-decoration:underline}}
h1{{font-size:40px;letter-spacing:-.02em;margin:12px 0 4px}}.lede{{color:var(--ink2);margin:0 0 20px}}.mute{{color:var(--ink2)}}
.bar{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:20px;position:sticky;top:0;background:var(--bg);padding:10px 0;z-index:1}}
.bar button{{font:inherit;font-size:14px;border:0;border-radius:980px;padding:6px 14px;background:var(--fill);color:var(--ink);cursor:pointer}}
.bar button[aria-pressed=true]{{background:var(--b);color:#fff}}
.bar input{{font:inherit;margin-left:auto;padding:7px 14px;border:0;border-radius:10px;background:var(--card);color:var(--ink);width:280px}}
.day{{background:var(--card);border-radius:14px;margin:0 0 14px;padding:4px 0}}.day h3{{font-size:13px;color:var(--ink2);font-weight:600;margin:10px 20px 4px}}
.ev{{border-top:1px solid var(--sep);font-size:14px}}.day h3+.ev{{border-top:0}}
div.ev,.ev>summary{{display:flex;align-items:baseline;gap:10px;padding:10px 20px;flex-wrap:wrap}}
.ev>summary{{cursor:pointer;list-style:none}}.ev>summary::-webkit-details-marker{{display:none}}
.ev>summary::after{{content:"›";color:var(--n);margin-left:auto;transition:transform .2s}}.ev[open]>summary::after{{transform:rotate(90deg)}}
time{{font-variant-numeric:tabular-nums;color:var(--ink2);width:42px}}.what{{font-weight:600}}
.m{{font-style:normal;display:inline-grid;place-items:center;width:18px;height:18px;border-radius:50%;color:#fff;font-size:11px;font-weight:700;background:var(--n);flex:none;align-self:center}}
.m.g{{background:var(--g)}}.m.r{{background:var(--r)}}.m.o{{background:var(--o)}}.m.b{{background:var(--b)}}
.body{{padding:0 20px 14px 72px}}table{{border-collapse:collapse;width:100%;font-size:13px}}
th{{text-align:left;font-weight:500;color:var(--ink2);padding:6px 10px;border-bottom:1px solid var(--sep)}}td{{padding:6px 10px;border-bottom:1px solid var(--sep);vertical-align:top}}
td .m{{width:15px;height:15px;font-size:10px;margin-right:8px;vertical-align:-2px}}.n{{text-align:right;white-space:nowrap}}
.err{{color:var(--r)}}.notes{{margin:0 0 8px;padding-left:18px;color:var(--ink2);font-size:13px}}
.raw{{margin-top:8px}}.raw summary{{cursor:pointer;color:var(--b);font-size:13px}}
pre{{background:var(--fill);border-radius:10px;padding:12px;font:12px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-all;max-height:480px;overflow:auto}}
.hide{{display:none!important}}.empty{{color:var(--ink2);padding:20px}}
h4{{font-size:13px;color:var(--ink2);margin:12px 0 6px;font-weight:600}}.ckhead{{margin:6px 0 2px;font-size:13px}}
.iss{{list-style:none;margin:4px 0 6px;padding:0;font-size:13px}}.iss li{{margin:3px 0}}.iss .m{{width:8px;height:8px;margin-right:8px;vertical-align:1px}}
.ok{{color:var(--g)}}.warn{{color:var(--o);font-weight:600}}
.its{{margin:2px 0 0}}.its summary{{cursor:pointer;color:var(--b);font-size:12px}}.its ul{{margin:4px 0;padding-left:18px;font-size:12px;color:var(--ink2);max-height:260px;overflow:auto}}
.lk{{font:inherit;border:0;background:none;color:var(--b);cursor:pointer;margin-left:16px;padding:0}}.lk:hover{{text-decoration:underline}}
.tabs{{display:flex;gap:4px;margin:0 0 18px;border-bottom:1px solid var(--sep)}}
.tabs button{{font:inherit;font-size:16px;font-weight:600;border:0;background:none;color:var(--ink2);padding:8px 14px;cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px}}
.tabs button[aria-selected=true]{{color:var(--ink);border-bottom-color:var(--b)}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:0 0 16px}}
.cards div,.cards button{{background:var(--card);border-radius:14px;padding:14px 18px}}
.cards button{{border:0;color:var(--ink);font:inherit;text-align:left;cursor:pointer}}
.cards b{{display:block;font-size:30px;letter-spacing:-.01em}}.cards span{{color:var(--ink2);font-size:13px}}
.cards small{{display:block;color:var(--ink2);font-size:12px}}
.panel{{background:var(--card);border-radius:14px;padding:12px 20px 16px;margin:0 0 14px;overflow-x:auto}}.panel h3{{font-size:16px;margin:4px 0 8px}}
.grid3{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}}
.bar select{{font:inherit;padding:6px 12px;border-radius:10px;border:0;background:var(--card);color:var(--ink)}}
#it td:nth-child(8){{min-width:260px}}.tag{{font-size:12px;padding:1px 8px;border-radius:980px;white-space:nowrap}}
.tag.open{{background:color-mix(in srgb,var(--r) 14%,transparent);color:var(--r)}}.tag.done{{background:color-mix(in srgb,var(--g) 14%,transparent);color:var(--g)}}
@media (max-width:700px){{.body{{padding-left:20px}}.bar input{{width:100%;margin-left:0}}}}
</style></head><body><main>
<a href="dashboard.html">← 返回看板</a> <button class="lk" id="lang" data-noi18n>English</button>
<h1>运行日志</h1>
<p class="lede">过去 {days} 天 · 刷新 {len(runs)} 次（成功 {n_ok}，失败或中断 {n_bad}）· 邮件已发送 {n_sent} 封 · 当前未解决问题 {n_open} 个 · {esc(last_txt)} · 生成于 {now:%Y-%m-%d %H:%M}</p>
<div class="tabs" role="tablist"><button role="tab" aria-selected="true" data-tab="log">运行记录</button><button role="tab" aria-selected="false" data-tab="iss">问题记录（月度分析）</button><button role="tab" aria-selected="false" data-tab="work">月度工作量</button></div>
<section id="tab-log">
<div class="bar" role="toolbar"><button aria-pressed="true" data-f="all">全部</button><button aria-pressed="false" data-f="run">刷新</button>
<button aria-pressed="false" data-f="mail">邮件</button><button aria-pressed="false" data-f="bad">只看失败/问题</button>
<input id="q" type="search" placeholder="搜索 OSS、客户、负责人、检查项、错误" aria-label="搜索日志"></div>
<div id="list">{''.join(body) or "<p class='empty'>过去一年没有记录。</p>"}</div>
<p id="none" class="empty hide">没有符合条件的记录。</p>
</section>
<section id="tab-iss" class="hide">
<p class="lede">每个问题 = 一个任务的一个检查项（或 Qing 的一个缺 Onsite SO 的 SN）。第一次检查出来算"发现"，之后某次检查不再出现算"解决"。
记录从 {since_txt} 开始；疑似服务器/网络异常导致的整批误报不计入。</p>
<div class="bar"><label>月份 <select id="mon"></select></label><label>检查 <select id="chk"><option value="">全部</option>
<option>现场收尾</option><option>Qing SO</option></select></label><input id="iq" type="search" placeholder="搜索客户、OSS、负责人、检查项" aria-label="搜索问题">
<button id="csv" type="button">导出 CSV（Excel）</button></div>
<div class="cards" id="cards"></div>
<div class="grid3"><div class="panel"><h3>按检查项</h3><table id="by-item"></table></div>
<div class="panel"><h3>按负责人</h3><table id="by-who"></table></div><div class="panel"><h3>按客户</h3><table id="by-cust"></table></div></div>
<div class="panel"><h3 id="it-title">问题明细</h3><table id="it"></table></div>
</section>
<section id="tab-work" class="hide">
<p class="lede">现场按已完成排期记录的完成日期统计；一条记录计一个项目。缺少、无效或未来的完成日期不计入月度统计，单独列出。</p>
<p class="lede">人员筛选显示该人员参与的整个项目；多人项目的数量没有分摊，不能将各人员结果相加。Inlab 已完成数据源尚待确认。</p>
<p class="lede">统计使用各财年最新成功导入的记录；源表修改会影响历史月份，尚未锁定月结快照。</p>
<p class="lede">现场实际数量来自收尾检查的 DUT 清单，按 Pass 和 Fail 行数统计；共享清单在同月只计一次，未确认状态或无法归月的数量需核对。</p>
<p class="lede">Inlab 按 Dock 日期统计已采集的接收任务，不代表已完成；历史覆盖不完整。人员筛选仅适用于现场。</p>
<p class="lede">Inlab 状态为最后采集状态；不在最新待办不代表已完成。TAT 按最后出现日期计算，DTG 和预计到期日基于数据记录时间。</p>
<p class="mute" id="work-source"></p>
<p class="mute" id="inlab-source"></p>
<div class="bar"><label>月份 <select id="work-month"></select></label><label>人员 <select id="work-person"></select></label>{excel_link}</div>
<div class="cards" id="work-cards"></div>
<div class="panel" id="work-detail"><h3>现场已完成明细</h3><table id="work-table"></table></div>
<div class="panel"><h3>完成日期待确认（所有月份）</h3><table id="work-pending"></table></div>
<div class="panel" id="inlab-detail"><h3>Inlab 接收任务明细</h3><table id="inlab-table"></table></div>
<div class="panel"><h3>Inlab Dock 日期待确认（所有月份）</h3><table id="inlab-pending"></table></div>
</section>
</main><script>
let mode='all';const q=document.getElementById('q');
function apply(){{const t=q.value.trim().toLowerCase();let any=false;
document.querySelectorAll('.day').forEach(d=>{{let shown=0;d.querySelectorAll('.ev').forEach(e=>{{
const ok=(mode==='all'||(mode==='bad'?e.dataset.bad==='1':e.dataset.kind===mode))&&(!t||e.dataset.text.includes(t));
e.classList.toggle('hide',!ok);if(ok)shown++}});d.classList.toggle('hide',!shown);if(shown)any=true}});
document.getElementById('none').classList.toggle('hide',any)}}
document.querySelectorAll('.bar button[data-f]').forEach(b=>b.onclick=()=>{{mode=b.dataset.f;
document.querySelectorAll('.bar button[data-f]').forEach(x=>x.setAttribute('aria-pressed',x===b));apply()}});
q.oninput=apply;
function tab(name){{document.querySelectorAll('.tabs button').forEach(b=>b.setAttribute('aria-selected',b.dataset.tab===name));
document.getElementById('tab-log').classList.toggle('hide',name!=='log');document.getElementById('tab-iss').classList.toggle('hide',name!=='iss');
document.getElementById('tab-work').classList.toggle('hide',name!=='work');
history.replaceState(null,'',name==='iss'?'#issues':name==='work'?'#workload':'#')}}
document.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>tab(b.dataset.tab));
const ISS={issue_rows(issues)},NOW=new Date('{now.isoformat(timespec="minutes")}');
const h=s=>String(s??'').replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}})[c]);
const WORK={workload.as_json(work)},wm=document.getElementById('work-month'),wp=document.getElementById('work-person');
const workMonths=[...new Set(WORK.rows.filter(r=>r.date).map(r=>r.date.slice(0,7)).concat(
 WORK.inlab.rows.filter(r=>r.dock&&!r.date_issue).map(r=>r.dock.slice(0,7)),['{now:%Y-%m}']))].sort().reverse();
wm.innerHTML=workMonths.map(m=>`<option value="${{h(m)}}">${{h(m)}}</option>`).join('')+'<option value="">全部月份</option>';
wm.value='{now:%Y-%m}';
const people=[...new Set(WORK.rows.flatMap(r=>r.people))].sort((a,b)=>a.localeCompare(b));
wp.innerHTML='<option value="">全部人员</option>'+people.map(p=>`<option data-noi18n value="${{h(p)}}">${{h(p)}}</option>`).join('');
document.getElementById('work-source').textContent=WORK.available
 ? '数据范围：'+Object.entries(WORK.sources).map(([fy,at])=>'FY'+fy+' · '+at).join('；')+'。仅包含已导入财年，不代表其他财年为零。'
 : '现场数据不可用或尚未导入，无法计算工作量。';
document.getElementById('inlab-source').textContent=WORK.inlab.available
 ? 'Inlab 已采集范围：'+WORK.inlab.first+' — '+WORK.inlab.last+'。不代表完整历史。'
 : 'Inlab 接收数据不可用或尚未导入。';
const workNum=v=>v===null?'—':String(v);
function workView(){{
 const owner=wp.value, m=wm.value, owned=WORK.rows.filter(r=>!owner||r.people.includes(owner));
 const rows=owned.filter(r=>r.date&&(!m||r.date.startsWith(m+'-'))),pending=owned.filter(r=>!r.date);
 const sum=k=>{{const values=rows.map(r=>r[k]), known=values.filter(v=>v!==null);
   return {{value:values.length&&!known.length?'—':known.reduce((a,b)=>a+b,0),missing:values.length-known.length}}}};
 const groups=[...new Map(rows.map(r=>[r.actual_group||r.locator,r])).values()];
 const known=groups.filter(r=>r.actual!==null&&r.actual_attributable);
 const review=groups.filter(r=>r.actual===null||!r.actual_attributable||r.actual_other>0).length;
 const actual=groups.length&&!known.length?'—':known.reduce((n,r)=>n+r.actual,0),total=sum('total');
 const stats=WORK.available?[[rows.length,'现场项目',''],[actual,'现场实际数量','待核对 '+review],
    [total.value,'排期 Total Qty（已填）','缺失 '+total.missing],[review,'实际数量待核对','']]:
    [['—','现场项目',''],['—','现场实际数量',''],['—','排期 Total Qty（已填）',''],['—','实际数量待核对','']];
 const inlab=WORK.inlab.rows.filter(r=>r.dock&&!r.date_issue&&(!m||r.dock.startsWith(m+'-')));
 const undated=WORK.inlab.rows.filter(r=>!r.dock||r.date_issue);
 document.getElementById('work-cards').innerHTML=stats.map(([v,label,note])=>`<button type="button" onclick="document.getElementById('work-detail').scrollIntoView()"><b>${{h(v)}}</b><span>${{h(label)}}</span><small>${{h(note)}}</small></button>`).join('')+
   `<button type="button" onclick="document.getElementById('inlab-detail').scrollIntoView()"><b>${{WORK.inlab.available?inlab.length:'—'}}</b><span>Inlab 接收任务</span><small>按 Dock 日期</small></button>`+
   '<div><b>—</b><span>Inlab 已完成</span><small>数据源待确认</small></div>';
 const actualText=r=>r.actual===null?'—':`${{r.actual}} (${{r.actual_fail}} fail)`;
 const actualNote=r=>r.actual===null?'DUT 数量不可用':!r.actual_attributable?'无法按月分配':r.actual_other>0?'存在其他状态':r.actual_shared?'共享清单，同月计一次':'已核对';
 const head='<thead><tr><th>完成日期</th><th>客户</th><th>OSS</th><th>人员</th><th>开始</th><th>结束</th><th class=n>现场实际数量</th><th class=n>排期 Total Qty</th><th>数量说明</th></tr></thead>';
 document.getElementById('work-table').innerHTML=head+'<tbody>'+(rows.map(r=>`<tr><td>${{h(r.date)}}</td><td data-noi18n>${{h(r.customer)}}</td><td data-noi18n>${{h(r.oss)}}</td><td data-noi18n>${{h(r.who)}}</td><td>${{h(r.start)}}</td><td>${{h(r.end)}}</td><td class=n title="${{h(r.actual_checked)}}">${{h(actualText(r))}}</td><td class=n>${{h(workNum(r.total))}}</td><td>${{h(actualNote(r))}}</td></tr>`).join('')+
   (rows.length?'':`<tr><td colspan=9 class=mute>${{WORK.available?'所选月份没有已完成记录。':'现场数据不可用或尚未导入。'}}</td></tr>`))+'</tbody>';
 const pendingHead='<thead><tr><th>客户</th><th>OSS</th><th>人员</th><th>原始日期</th><th>原因</th><th class=n>现场实际数量</th></tr></thead>';
 document.getElementById('work-pending').innerHTML=pendingHead+'<tbody>'+(pending.map(r=>`<tr><td data-noi18n>${{h(r.customer)}}</td><td data-noi18n>${{h(r.oss)}}</td><td data-noi18n>${{h(r.who)}}</td><td>${{h(r.raw_date)}}</td><td>${{h(r.date_issue)}}</td><td class=n>${{h(actualText(r))}}</td></tr>`).join('')+
   (pending.length?'':`<tr><td colspan=6 class=mute>${{WORK.available?'没有待确认的日期。':'现场数据不可用或尚未导入。'}}</td></tr>`))+'</tbody>';
 const inlabHead='<thead><tr><th>任务键</th><th>型号</th><th>SN</th><th>料号</th><th>客户</th><th>最后采集状态</th><th>TAT（最后出现时）</th><th>DTG（采集时）</th><th>Dock</th><th>预计到期</th><th>数据记录时间</th><th>最后出现</th><th>最新待办</th><th>日期核对</th></tr></thead>';
 const inlabRows=rs=>rs.map(r=>`<tr><td data-noi18n>${{h(r.key)}}</td><td data-noi18n>${{h(r.model)}}</td><td data-noi18n>${{h(r.sn)}}</td><td data-noi18n>${{h(r.pn)}}</td><td data-noi18n>${{h(r.customer)}}</td><td data-noi18n>${{h(r.status)}}</td><td>${{h(r.tat)}}</td><td>${{h(r.dtg)}}</td><td>${{h(r.dock)}}</td><td>${{h(r.due)}}</td><td>${{h(r.observed)}}</td><td>${{h(r.seen)}}</td><td>${{r.current?'仍在最新待办':'未出现，完成状态未知'}}</td><td>${{h(r.date_issue)}}</td></tr>`).join('');
 document.getElementById('inlab-table').innerHTML=inlabHead+'<tbody>'+(inlabRows(inlab)||`<tr><td colspan=14 class=mute>${{WORK.inlab.available?'所选月份没有已采集的接收任务。':'Inlab 接收数据不可用或尚未导入。'}}</td></tr>` )+'</tbody>';
 document.getElementById('inlab-pending').innerHTML=inlabHead+'<tbody>'+(inlabRows(undated)||`<tr><td colspan=14 class=mute>${{WORK.inlab.available?'没有待确认的日期。':'Inlab 接收数据不可用或尚未导入。'}}</td></tr>` )+'</tbody>';
}}
[wm,wp].forEach(e=>e.onchange=workView);workView();
const mon=document.getElementById('mon'),chk=document.getElementById('chk'),iq=document.getElementById('iq');
const months=[...new Set(ISS.map(i=>i.first.slice(0,7)).concat([NOW.toISOString().slice(0,7)]))].sort().reverse();
mon.innerHTML=months.map(m=>`<option value="${{m}}">${{m}}</option>`).join('')+'<option value="">全部时间</option>';
const days=(a,b)=>((b?new Date(b):NOW)-new Date(a))/864e5;
let shown=[];
function view(){{const m=mon.value,c=chk.value,t=iq.value.trim().toLowerCase();
const start=m?m+'-01':'0000',end=m?(m.slice(5)==='12'?(+m.slice(0,4)+1)+'-01-01':m.slice(0,5)+String(+m.slice(5)+1).padStart(2,'0')+'-01'):'9999';
const xs=ISS.filter(i=>(!c||i.check===c)&&(!t||[i.customer,i.oss,i.who,i.item,i.msg,...i.items].join(' ').toLowerCase().includes(t)));
const found=xs.filter(i=>i.first>=start&&i.first<end),fixed=xs.filter(i=>i.resolved&&i.resolved>=start&&i.resolved<end);
const openEnd=xs.filter(i=>i.first<end&&(!i.resolved||i.resolved>=end));
shown=xs.filter(i=>i.first<end&&(!i.resolved||i.resolved>=start)).sort((a,b)=>(!!a.resolved-!!b.resolved)||b.first.localeCompare(a.first));
const avg=fixed.length?(fixed.reduce((s,i)=>s+days(i.first,i.resolved),0)/fixed.length).toFixed(1):'—';
const longest=openEnd.length?Math.max(...openEnd.map(i=>days(i.first,end<'9999'&&new Date(end)<NOW?end:null))).toFixed(0):'—';
document.getElementById('cards').innerHTML=[[found.length,'新发现'],[fixed.length,'已解决'],[openEnd.length,m?'月末仍未解决':'当前未解决'],
[avg,'平均解决天数'],[longest,'未解决中最久（天）']].map(([v,l])=>`<div><b>${{v}}</b><span>${{l}}</span></div>`).join('');
const group=(id,key)=>{{const g={{}};const add=(i,k)=>{{const r=g[i[key]]??={{n:0,f:0,o:0}};r[k]++}};
found.forEach(i=>add(i,'n'));fixed.forEach(i=>add(i,'f'));openEnd.forEach(i=>add(i,'o'));
const rows=Object.entries(g).sort((a,b)=>b[1].n-a[1].n||b[1].o-a[1].o);
document.getElementById(id).innerHTML='<thead><tr><th></th><th class=n>新发现</th><th class=n>已解决</th><th class=n>未解决</th></tr></thead><tbody>'+
(rows.map(([k,r])=>`<tr><td>${{h(k)}}</td><td class=n>${{r.n}}</td><td class=n>${{r.f}}</td><td class=n>${{r.o}}</td></tr>`).join('')||'<tr><td colspan=4 class=mute>没有记录</td></tr>')+'</tbody>'}};
group('by-item','item');group('by-who','who');group('by-cust','customer');
document.getElementById('it-title').textContent=`问题明细（${{m||'全部时间'}} 期间存在过的 ${{shown.length}} 个）`;
document.getElementById('it').innerHTML='<thead><tr><th>状态</th><th>检查项</th><th>客户</th><th>OSS</th><th>负责人</th><th>首次发现</th><th>解决</th><th>最新说明</th><th class=n>天数</th></tr></thead><tbody>'+
(shown.map(i=>`<tr><td><span class="tag ${{i.resolved?'done':'open'}}">${{i.resolved?(i.how||'已解决'):'未解决'}}</span></td><td>${{h(i.item)}}</td><td>${{h(i.customer)}}</td>
<td>${{h(i.oss)}}</td><td>${{h(i.who)}}</td><td>${{i.first.replace('T',' ')}}</td><td>${{i.resolved?i.resolved.replace('T',' '):''}}</td><td>${{h(i.msg)}}${{i.items.length?`<details class="its"><summary>查看 ${{i.items.length}} 条明细</summary><ul>${{i.items.map(x=>'<li>'+h(x)+'</li>').join('')}}</ul></details>`:''}}</td>
<td class=n>${{days(i.first,i.resolved).toFixed(1)}}</td></tr>`).join('')||'<tr><td colspan=9 class=mute>这个月没有问题记录</td></tr>')+'</tbody>'}}
[mon,chk].forEach(x=>x.onchange=view);iq.oninput=view;
document.getElementById('csv').onclick=()=>{{const cols=['check','item','customer','oss','who','status','first','resolved','how','msg'];
const head=['检查','检查项','客户','OSS','负责人','严重度','首次发现','解决时间','解决方式','最新说明','天数','明细'];
const cell=v=>'"'+String(T(String(v??''))).replace(/"/g,'""')+'"';
const lines=[head.map(cell).join(',')].concat(shown.map(i=>cols.map(k=>cell(k==='status'?(i.status==='fail'?'有缺漏':'需要留意'):i[k])).concat([cell(days(i.first,i.resolved).toFixed(1)),cell(i.items.join('\\n'))]).join(',')));
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\\ufeff'+lines.join('\\r\\n')],{{type:'text/csv'}}));
a.download=T(`问题记录-${{mon.value||'全部'}}.csv`);a.click();URL.revokeObjectURL(a.href)}};
view();if(location.hash==='#issues')tab('iss');else if(location.hash==='#workload')tab('work');
</script>{i18n.script()}</body></html>"""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(doc, encoding="utf-8")
    tmp.replace(path)


def write_logs(out_dir: Path, mail_entries: list[dict], days: int = 365, now: datetime | None = None,
               log_dir: Path = LOG_DIR, checks: list[dict] | None = None,
               workload_data: dict | None = None) -> Path:
    """checks: findings.load_history(...) runs; problems are tracked across them (findings.timeline)."""
    import findings
    now = now or datetime.now()
    since = now - timedelta(days=days)
    checks = [c for c in checks or [] if c["at"] >= since]
    issues = findings.timeline(checks)
    path = out_dir / "logs.html"
    if workload_data and (workload_data["available"] or workload_data.get("inlab", {}).get("available")):
        workload_data = {**workload_data, "excel_available": False}
        try:
            workload.write_excel(out_dir / "monthly-workload.xlsx", workload_data)
        except OSError as exc:
            print(f"Monthly workload Excel could not be written: {exc}", file=sys.stderr)
        else:
            workload_data["excel_available"] = True
    write_page(path, now, load_runs(since, now, log_dir), load_mail_events(since, mail_entries, log_dir),
               days, checks, issues, workload_data)
    return path
