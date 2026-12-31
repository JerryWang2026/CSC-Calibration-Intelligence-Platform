"""One-click Outlook mail to the onsite owner about close-out checklist problems (dashboard 'csc-mail:' link).

  pythonw scripts/onsite_mail.py csc-mail:<OSS number>   open an Outlook draft for that job, then wait until it is sent
  python  scripts/onsite_mail.py --sync                  mark logged drafts as sent when they show up in Sent Items
The draft goes To the job's owner(s), CC me, lists every failing step with SN details and folder paths, and embeds a
screenshot of the job's dashboard card. Each draft carries a unique tag in the subject; it only counts as sent once a
mail with that tag is found in Outlook's Sent Items. History lives in .local/onsite_mail_log.json and is shown on the
dashboard.
"""
import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402
import i18n  # noqa: E402

OWNERS = {  # owner name as written in the onsite schedule ('Who' column) -> Outlook recipient
    "qing": ("Xiong, Qing", "qing.xiong@emerson.com"),
    "chunlei": ("Liu, Chunlei", "chunlei.liu@emerson.com"),
    "wantao": ("Wantao, Chang", "chang.wantao@emerson.com"),
    "chao": ("Chen, Chao", "chao.chen@emerson.com"),
}
LOG = L.ROOT / ".local" / "onsite_mail_log.json"
DASHBOARD = L.ROOT / ".local" / "reports" / "dashboard.html"
DEFAULT_CC = "wei-ww.wang@emerson.com"  # override with ONSITE_MAIL_CC in .env
PROBLEM = ("fail", "warn")
WAIT_SENT_MINUTES = 120


def owner_names(who: str) -> list[str]:
    return [p.strip() for p in re.split(r"[/,，、&+]| and ", who or "") if p.strip()]


def recipients(who: str) -> tuple[list[tuple[str, str]], list[str]]:
    """('Wantao/Qing') -> ([(name, email), ...], [owner names with no known address])."""
    known, unknown = [], []
    for p in owner_names(who):
        hit = OWNERS.get(p.casefold())
        if hit and hit not in known:
            known.append(hit)
        elif not hit:
            unknown.append(p)
    return known, unknown


def job_key(c: dict) -> str:
    """First OSS number of a checklist result ('OSS-106611' -> '106611'); the dashboard link carries it."""
    m = re.search(r"(?<!\d)(1\d{5})(?!\d)", c.get("oss") or "")
    return m.group(1) if m else ""


def problems(c: dict) -> list[dict]:
    return [s for s in c.get("steps", []) if s.get("status") in PROBLEM and (s.get("msg") or s.get("items"))]


def digest(c: dict) -> str:
    """Fingerprint of the job's open problems, to tell whether they changed after a mail was sent."""
    key = [(s["name"], s["status"], s.get("msg"), [(i.get("sn"), i.get("why")) for i in s.get("items") or []])
           for s in problems(c)]
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:16]


def read_log() -> list[dict]:
    try:
        return json.loads(LOG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def write_log(entries: list[dict]) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")


def latest_by_job(entries: list[dict] | None = None) -> dict[str, dict]:
    """OSS number -> newest sent mail (or newest draft when none was sent)."""
    out = {}
    for e in entries if entries is not None else read_log():
        cur = out.get(e["oss"])
        if cur is None or (e.get("sent") or "", e["created"]) > (cur.get("sent") or "", cur["created"]):
            out[e["oss"]] = e
    return out


def location(s: dict) -> str:
    p = s.get("path") or ""
    return p if p.startswith("http") else str(PureWindowsPath(p)) if p else ""


def body_html(c: dict, cid: str | None) -> str:
    esc = html.escape
    td = "border:1px solid #ccc;padding:6px 8px;vertical-align:top"
    names = "、".join(owner_names(c.get("who"))) or "各位"
    when = " ~ ".join(filter(None, [c.get("start"), c.get("end")]))
    rows = []
    for s in problems(c):
        items = "".join("<li>" + (f"<b>{esc(i['sn'])}</b> " if i.get("sn") else "")
                        + (f"({esc(i['model'])}) " if i.get("model") else "") + esc(i.get("why") or "") + "</li>"
                        for i in s.get("items") or [])
        color = "#d70015" if s["status"] == "fail" else "#b25000"
        rows.append(f"<tr><td style='{td};white-space:nowrap;font-weight:600;color:{color}'>{esc(s['name'])}</td>"
                    f"<td style='{td}'>{esc(s.get('msg') or s.get('text') or '')}"
                    + (f"<ul style='margin:4px 0 0;padding-left:18px'>{items}</ul>" if items else "")
                    + f"</td><td style='{td};font-size:12px;color:#555'>{esc(location(s))}</td></tr>")
    table = (f"<table style='border-collapse:collapse;font-size:13px'><tr style='background:#f2f2f2'>"
             f"<th style='{td}'>检查项</th><th style='{td}'>需要补充 / 更改的内容</th><th style='{td}'>位置</th></tr>"
             + "".join(rows) + "</table>")
    shot = f"<p>看板截图：</p><img src='cid:{cid}' style='max-width:900px;border:1px solid #ddd'>" if cid else ""
    return (f"<div style='font-family:Segoe UI,Microsoft YaHei,sans-serif;font-size:14px'>"
            f"<p>Hi {esc(names)},</p>"
            f"<p><b>{esc(c.get('customer', ''))}</b>（{esc(c.get('oss', ''))}，{esc(when)}）的现场收尾核查还有以下问题，"
            f"请按下表补充或更改，完成后回复我，谢谢！</p>{table}"
            f"<p style='color:#555;font-size:12px'>服务器文件夹：{esc(location({'path': c.get('path')}))}</p>{shot}"
            f"<p style='color:#888;font-size:12px'>此邮件由 CSC 校准看板生成（{datetime.now():%Y-%m-%d %H:%M}）。</p></div>")


def screenshot(key: str, out: Path, en: bool = False) -> bool:
    """PNG of the job's card on the current dashboard; False when the card or a browser is unavailable."""
    if not DASHBOARD.exists():
        return False
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="msedge", headless=True)
            try:
                page = b.new_page(viewport={"width": 1200, "height": 900}, device_scale_factor=2)
                page.add_init_script(f"localStorage.setItem('csc-lang','{'en' if en else 'zh'}')")
                # the refresh monitor may reload the page mid-capture; a static snapshot does not need it
                page.route("**/refresh-status.html*", lambda route: route.abort())
                page.goto(DASHBOARD.as_uri())
                page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
                card = page.locator(f"article[data-mail='{key}']").first
                if not card.count():
                    log_error(f"screenshot OSS-{key}: card not on dashboard")
                    return False
                card.evaluate("e => e.querySelectorAll('.mailbar').forEach(x => x.remove())")
                card.screenshot(path=str(out))
                return True
            finally:
                b.close()
    except Exception as e:
        log_error(f"screenshot OSS-{key}: {e}")
        return False


def log_error(msg: str) -> None:
    """pythonw has no console: keep failures in .local/logs/onsite_mail.log."""
    try:
        f = L.ROOT / ".local" / "logs" / "onsite_mail.log"
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as out:
            out.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


def dashboard_run_id() -> str:
    """Refresh run the current dashboard belongs to (used while a full refresh is running)."""
    try:
        m = re.search(r'data-refresh-run="([^"]*)"', DASHBOARD.read_text(encoding="utf-8"))
    except OSError:
        return ""
    return m.group(1) if m else ""


STATUS = L.ROOT / ".local" / "reports" / "refresh-status.html"
STATUS_RE = re.compile(r"parent\.postMessage\((\{.*\}), '\*'\)", re.S)


def regenerate_dashboard() -> None:
    """Rebuild the dashboard after a mail is sent. Open pages reload when the published status id differs from
    their own, so the rebuilt page gets a new id and the status file announces it: pages reload once, then match."""
    try:
        text = STATUS.read_text(encoding="utf-8")
        status = json.loads(STATUS_RE.search(text).group(1))
    except (OSError, AttributeError, ValueError):
        status = None
    if not status or status.get("state") == "running" or not status.get("generated"):
        # a full refresh is running (it will publish its own dashboard) or no status yet: keep the page's id
        run_id, status = dashboard_run_id(), None
    else:
        run_id = f"{str(status['id']).split('+mail-')[0]}+mail-{datetime.now():%H%M%S}"
    env = {**os.environ, "CSC_REFRESH_RUN_ID": run_id}
    r = subprocess.run([sys.executable, str(Path(__file__).with_name("report.py"))], cwd=L.ROOT, env=env, capture_output=True)
    if r.returncode:
        log_error(f"report.py exit {r.returncode}: {r.stderr[-300:]!r}")
        return
    if status:
        status["id"] = run_id
        payload = json.dumps(status, ensure_ascii=True).replace("<", "\\u003c")
        tmp = STATUS.with_suffix(".mail.tmp")
        tmp.write_text(STATUS_RE.sub(lambda _: f"parent.postMessage({payload}, '*')", text), encoding="utf-8")
        tmp.replace(STATUS)


def load_job(key: str) -> dict | None:
    import psycopg
    import report
    L.load_env()
    with psycopg.connect() as conn:
        return next((c for c in report.load_onsite_check(conn) if job_key(c) == key), None)


def outlook():
    import win32com.client
    app = win32com.client.Dispatch("Outlook.Application")
    return app, app.GetNamespace("MAPI")


def compose(key: str, en: bool = False) -> dict:
    tr = i18n.translate if en else (lambda s: s)
    c = load_job(key)
    if c is None:
        raise RuntimeError(tr(f"看板里没有 OSS-{key} 的核查结果，请先刷新数据"))
    if not problems(c):
        raise RuntimeError(tr(f"OSS-{key} 目前没有需要更改的问题"))
    to, unknown = recipients(c.get("who"))
    now = datetime.now()
    tag = f"CSC-{key}-{now:%y%m%d%H%M%S}"
    with tempfile.TemporaryDirectory() as td:
        # build everything before touching Outlook, so a slow screenshot never holds an Outlook call open
        png = Path(td) / f"OSS-{key}.png"
        cid = png.name if screenshot(key, png, en) else None  # Outlook resolves cid:<attachment file name>
        body = body_html(c, cid)
        subject = f"[现场收尾] {c.get('customer', '')} {c.get('oss', '')} 需要补充/更改 [{tag}]"
        if en:
            body, subject = i18n.translate_html(body), i18n.translate(subject)
        app, _ = outlook()
        mail = app.CreateItem(0)
        mail.To = "; ".join(e for _, e in to)
        mail.CC = os.environ.get("ONSITE_MAIL_CC") or DEFAULT_CC
        mail.Subject = subject
        if cid:
            mail.Attachments.Add(str(png))
        mail.HTMLBody = body
        mail.Display(False)
    entry = {"oss": key, "customer": c.get("customer", ""), "who": c.get("who", ""), "to": [n for n, _ in to],
             "unknown": unknown, "subject": subject, "tag": tag, "digest": digest(c),
             "created": now.isoformat(timespec="seconds"), "sent": None}
    entries = read_log()
    entries.append(entry)
    write_log(entries)
    return entry


def find_sent(ns, tag: str):
    items = ns.GetDefaultFolder(5).Items  # 5 = olFolderSentMail
    hits = items.Restrict(f"@SQL=\"urn:schemas:httpmail:subject\" like '%{tag}%'")
    return hits.GetFirst() if hits.Count else None


def sync(entries: list[dict] | None = None) -> int:
    """Mark drafts as sent when their tagged mail is in Sent Items. Returns how many changed."""
    entries = read_log() if entries is None else entries
    pending = [e for e in entries if not e.get("sent")]
    if not pending:
        return 0
    _, ns = outlook()
    changed = 0
    for e in pending:
        m = find_sent(ns, e["tag"])
        if m is not None:
            e["sent"] = m.SentOn.strftime("%Y-%m-%dT%H:%M:%S")
            changed += 1
    if changed:
        write_log(entries)
    return changed


def wait_sent(tag: str) -> bool:
    """Poll Sent Items until the draft with this tag is sent (or give up), then refresh the dashboard."""
    _, ns = outlook()
    end = time.monotonic() + WAIT_SENT_MINUTES * 60
    while time.monotonic() < end:
        time.sleep(10)
        if find_sent(ns, tag) is not None:
            sync()
            regenerate_dashboard()
            return True
    return False


def alert(msg: str, en: bool = False) -> None:
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, i18n.translate(msg) if en else msg,
                                     "CSC onsite close-out mail" if en else "CSC 现场收尾邮件", 0x30)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("link", nargs="?", help="csc-mail:<OSS number>[?lang=en]")
    ap.add_argument("--sync", action="store_true", help="mark logged drafts that are now in Sent Items as sent")
    a = ap.parse_args()
    if a.sync:
        try:
            print(json.dumps({"marked_sent": sync()}))
        except Exception as e:  # Outlook not running / not signed in: drafts stay pending until the next sync
            print(json.dumps({"marked_sent": 0, "error": str(e)[:200]}, ensure_ascii=False))
        return 0
    en = "lang=en" in (a.link or "")
    m = re.search(r"(1\d{5})", a.link or "")
    if not m:
        alert(f"链接里没有 OSS 编号：{a.link}", en)
        return 1
    try:
        entry = compose(m.group(1), en)
    except Exception as e:
        alert(f"生成邮件失败：{e}", en)
        return 1
    if entry["unknown"]:
        alert(f"排班里的 {'、'.join(entry['unknown'])} 没有对应邮箱，请在草稿里手动填写收件人。", en)
    wait_sent(entry["tag"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
