"""Onsite close-out checklist (read-only; follows the team's 'onsite checklist' draw.io flow).

  python scripts/check_onsite.py [--fy 2027] [--dry]
For every started job in the onsite record (completed + in progress):
  1 OSS number     the onsite record row carries an OSS number
  2 Server folder  a folder named ...OSS-<n>... exists under the onsite server
  01 / 04 / 06     '01 Shipped equipment', '04 Temp and Humidity', '06 cal data' each hold at least one file
  02 DUT list      '02 DUT equipment list' holds the Daily Report with the calibrated SNs
  03 Verify log    '03 Standard verify log' holds at least 3 files (before / during / after)
  05 Cal certs     every SN in the DUT list has a file under '05 Cal cert' (any subfolder)
  NI website     every NI-format cert (customer_SN_date.pdf) shows the same SN + cal date on sine.ni.com
  SharePoint     the same folder is archived in OneDrive '* TM-GSGC Records Management - <year>' with the same PDF certs
  SO closed      APEX '114. CSC Onsite Open Order' (scripts/collect_onsite_so.py) no longer lists the OSS number
Results are stored per OSS as source records (data source 'onsite_check'); the report reads the latest run.
Daily Report contents are cached by file size+mtime in .local/cache so unchanged workbooks are not re-read.
"""
import argparse
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402
from collect_matrix import copy_open_file  # noqa: E402
from collect_onsite import current_fy  # noqa: E402
from collect_onsite_so import load_open, oss_in  # noqa: E402

SERVER_ROOT = r"\\cn-sha-mfgtest\csc\Calibration onsite activity\02 Non-Napa Cal Certs"
ARCHIVE_GLOB = "*TM-GSGC Records Management - *"
CACHE = L.ROOT / ".local" / "cache" / "dut_lists.json"
RANK = {"ok": 0, "wait": 1, "warn": 2, "fail": 3}

ONSITE_SQL = """
WITH latest AS (
    SELECT max(r.id) AS id FROM ingestion_run r JOIN data_source s ON s.id = r.data_source_id
    WHERE s.code = 'onsite_record' AND r.status LIKE 'completed%%'
      AND EXISTS (SELECT 1 FROM source_record_presence x WHERE x.ingestion_run_id = r.id)
)
SELECT v.content FROM source_record_presence p
JOIN latest ON latest.id = p.ingestion_run_id
JOIN raw_source_record rr ON rr.id = p.raw_source_record_id AND rr.source_locator LIKE %s
JOIN LATERAL (SELECT content FROM source_record_version WHERE id = p.source_record_version_id
              OR (p.source_record_version_id IS NULL AND raw_source_record_id = rr.id) ORDER BY id DESC LIMIT 1) v ON true
"""


def oss_numbers(text: str) -> list[str]:
    """'OSS-107269&107265' / 'OSS-107236 OSS-107237' -> ['107269', '107265']"""
    return re.findall(r"(?<!\d)(1\d{5})(?!\d)", text or "") if "OSS" in (text or "").upper() else []


def index_folders(root: Path) -> dict[str, Path]:
    out = {}
    if root.is_dir():
        for d in root.iterdir():
            if d.is_dir():
                for n in oss_numbers(d.name):
                    out.setdefault(n, d)
    return out


def files_under(d: Path) -> list[str]:
    if not d.is_dir():
        return []
    return [f for _, _, fs in os.walk(d) for f in fs]


JUNK = {".ds_store", "thumbs.db", "desktop.ini"}

# server sub-folders that only need to hold files: (prefix, step name, folder label, minimum files, why)
CONTENT = {
    "01": ("01 发货清单", "01 Shipped equipment", 1, ""),
    "03": ("03 标准核查", "03 Standard verify log", 3, "需要 before / during / after 3 份标准核查记录"),
    "04": ("04 温湿度", "04 Temp and Humidity", 1, ""),
    "06": ("06 校准数据", "06 cal data", 1, ""),
}


def subdir(folder: Path, prefix: str, label: str) -> Path:
    """Sub-folder by its number ('06 cal data' / '06 Cal data'); falls back to the standard name."""
    try:
        hit = next((d for d in folder.iterdir() if d.is_dir() and d.name.startswith(prefix + " ")), None)
    except OSError:
        hit = None
    return hit or folder / label


def content_step(folder: Path, prefix: str, miss: str) -> dict:
    name, label, need, why = CONTENT[prefix]
    d = subdir(folder, prefix, label)
    n = sum(not f.startswith("~$") and f.lower() not in JUNK for f in files_under(d))
    if n >= need:
        return step(name, "ok", f"{n} 个", "", d)
    text = f"{n}/{need}" if need > 1 else ("空" if d.is_dir() else "缺文件夹")
    msg = f"{d.name} " + ("文件夹不存在" if not d.is_dir() else f"只有 {n} 个文件" if n else "里没有文件")
    return step(name, miss, text, msg + (f"，{why}" if why else ""), d)


def has_sn(sn: str, names_upper: list[str]) -> bool:
    pat = re.compile(rf"(?<![0-9A-Z]){re.escape(sn.upper())}(?![0-9A-Z])")
    return any(pat.search(n) for n in names_upper)


LOOKALIKE = str.maketrans("OIL", "011")


def tokens(names: list[str]) -> dict[str, str]:
    """SN-like tokens in file names -> the first file name carrying them."""
    out = {}
    for n in names:
        for t in re.findall(r"[0-9A-Z]{4,}", Path(n).stem.upper()):
            out.setdefault(t, n)
    return out


def diagnose(sn: str, cert_names: list[str], folder: Path) -> str:
    """Why a DUT SN has no certificate in 05 Cal cert: typo, misfiled, near match, or simply absent."""
    import difflib
    u = sn.upper()
    toks = tokens(cert_names)
    for t, n in toks.items():
        if t != u and len(t) == len(u) and t.translate(LOOKALIKE) == u.translate(LOOKALIKE):
            diff = ", ".join(f"第{i + 1}位 {a}→{b}" for i, (a, b) in enumerate(zip(u, t)) if a != b)
            return f"证书在，文件名是 {t}（{diff}，字母 O/I 与数字 0/1 混淆）。改正 DUT 清单的 SN 即可：{n}"
    cert_dir = folder / "05 Cal cert"
    for dp, _, fs in os.walk(folder):
        if Path(dp).is_relative_to(cert_dir):
            continue
        hit = next((f for f in fs if has_sn(u, [f.upper()])), None)
        if hit:
            return f"证书放错位置：在 {Path(dp).relative_to(folder)}\\{hit}，没有放进 05 Cal cert"
    near = difflib.get_close_matches(u, list(toks), n=1, cutoff=0.75)
    if near:
        return f"没有完全匹配；最接近的是 {near[0]}（{toks[near[0]]}），请核对 SN 是否抄错"
    return "05 Cal cert 里没有相近的文件名，证书可能还没出或没上传"


def sheet_table(ws) -> tuple[set[str], list[dict]]:
    """(OSS numbers in the sheet's 'Document ID', SN rows under the 'No. | Model | SN | Status' header)."""
    ids, rows, cols = set(), [], None
    for r in ws.iter_rows(values_only=True):
        cells = [L.clean(x) for x in r]
        low = [c.lower() for c in cells]
        if cols is None:
            if any(c.lower().startswith("document id") for c in cells):  # value may sit in the next cell
                ids.update(re.findall(r"1\d{5}", " ".join(cells).replace(" ", "")))
            sn_i = next((i for i, c in enumerate(low) if c in ("sn", "serial number")), None)
            no_i = next((i for i, c in enumerate(low) if c in ("no.", "no", "#")), None)
            if sn_i is not None and no_i is not None:
                cols = (sn_i, next((i for i, c in enumerate(low) if c in ("model", "type")), None),
                        next((i for i, c in enumerate(low) if c == "status"), None), no_i)
            continue
        no = cells[cols[3]] if cols[3] < len(cells) else ""
        if not re.fullmatch(r"\d+(\.0)?", no):
            continue  # page footers / blank rows between printed pages
        get = lambda i: cells[i] if i is not None and i < len(cells) else ""  # noqa: E731
        sn = get(cols[0])
        if sn:
            rows.append({"sn": sn[:-2] if sn.endswith(".0") else sn, "model": get(cols[1]), "status": get(cols[2])})
    return ids, rows


def read_dut(path: Path, nums: list[str]) -> list[dict]:
    """SN rows of the sheet whose Document ID is this job's OSS; otherwise the largest filled sheet."""
    import openpyxl
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / ("dut" + path.suffix)
        copy_open_file(path, tmp)
        wb = openpyxl.load_workbook(tmp, read_only=True, data_only=True)
        try:
            tables = [sheet_table(ws) for ws in wb.worksheets if ws.title.strip().lower() not in ("sn list", "revision history", "how_to_fill")]
        finally:
            wb.close()
    mine = [rows for ids, rows in tables if ids & set(nums) and rows]
    return max(mine or [rows for _, rows in tables] or [[]], key=len)


def dut_file(folder: Path) -> Path | None:
    d = folder / "02 DUT equipment list"
    if not d.is_dir():
        return None
    xs = [f for f in d.iterdir() if f.suffix.lower() in (".xlsx", ".xlsm") and not f.name.startswith("~$")]
    daily = [f for f in xs if "daily report" in f.name.lower() or re.search(r"calibration report", f.name, re.I)]
    return (daily or [f for f in xs if "failure" not in f.name.lower()] or [None])[0]


def step(name, status, text, msg="", path=None, items=None):
    return {"name": name, "status": status, "text": text, "msg": msg, "path": str(path) if path else "", "items": items or []}


def check_job(job: dict, server: dict, archive: dict, cache: dict, folder_planned: dict,
              server_root: Path, today: date, grace: int, ni: "NiSite") -> dict:
    """Missing items only count as problems from <end date + grace days>; before that the job is 准备中 (wait)."""
    end = next((job.get(k) for k in ("end", "done_date", "start") if job.get(k)), None)
    ready_on = date.fromisoformat(end[:10]) + timedelta(days=grace) if end else None
    ready = ready_on is not None and today >= ready_on
    miss = "fail" if ready else "wait"
    base = {"ready_on": ready_on.isoformat() if ready_on else None, "path": str(server_root)}
    planned = sum(v for v in (job.get("boards") or {}).values() if isinstance(v, (int, float)))
    nums = oss_numbers(job.get("oss", ""))
    steps = [step("OSS 编号", "ok", "已填", nums and "OSS-" + "/".join(nums) or "")]
    if not nums:
        steps[0] = step("OSS 编号", miss, "缺", "排班表没有填写 OSS 编号")
        return {**base, "steps": steps, "planned": planned}
    folder = next((server[n] for n in nums if n in server), None)
    if folder is None:
        steps.append(step("服务器文件夹", miss, "未建", f"服务器上没有 OSS-{nums[0]} 文件夹", server_root))
        return {**base, "steps": steps, "planned": planned}
    base["path"] = str(folder)
    steps.append(step("服务器文件夹", "ok", "已建", folder.name, folder))
    planned = folder_planned.get(folder, planned)
    steps.append(content_step(folder, "01", miss))

    dut_dir = folder / "02 DUT equipment list"
    f = dut_file(folder)
    rows = []
    if f is None:
        steps.append(step("02 DUT 清单", miss, "缺", "02 DUT equipment list 里没有 Daily Report", dut_dir))
    else:
        st = f.stat()
        key, fp = f"{f}|{','.join(nums)}", f"v3:{st.st_size}:{st.st_mtime_ns}"  # bump v<n> when the parser changes
        if cache.get(key, {}).get("fp") == fp:
            rows = cache[key]["rows"]
        else:
            try:
                rows = read_dut(f, nums)
            except Exception as e:  # unreadable workbook is a finding, not a crash
                steps.append(step("02 DUT 清单", "fail", "打不开", f"{f.name}: {e}", dut_dir))
                return {**base, "steps": steps, "planned": planned, "folder": folder.name}
            cache[key] = {"fp": fp, "rows": rows}
        fails = sum("fail" in r["status"].lower() for r in rows)
        txt = f"{len(rows)} · {fails} fail" if fails else f"{len(rows)} 台"
        if not rows:
            steps.append(step("02 DUT 清单", miss, "空", f"{f.name} 里没有 SN", dut_dir))
        elif planned and planned not in (len(rows), len(rows) - fails):
            # schedule count is the plan; the DUT list is what was actually calibrated, so this is info, not a problem
            steps.append(step("02 DUT 清单", "ok", txt, f"{f.name}（排班计划 {planned} 台，实际以 DUT 清单为准）", dut_dir))
        else:
            steps.append(step("02 DUT 清单", "ok", txt, f.name, dut_dir))
    steps += [content_step(folder, "03", miss), content_step(folder, "04", miss)]

    cert_dir = folder / "05 Cal cert"
    cert_files = files_under(cert_dir)
    certs = [n.upper() for n in cert_files]
    if rows:
        need = [r for r in rows if "fail" not in r["status"].lower()]  # fail boards get no certificate by design
        skipped = len(rows) - len(need)
        lack = [r for r in need if not has_sn(r["sn"], certs)]
        txt = f"{len(need) - len(lack)}/{len(need)}"
        fnote = f"{skipped} 台 fail 不出证书" if skipped else ""
        if not lack:
            steps.append(step("05 证书", "ok", txt, fnote, cert_dir))
        else:
            items = [{"sn": r["sn"], "model": r["model"], "why": diagnose(r["sn"], cert_files, folder)} for r in lack]
            typo = {r["sn"].upper().translate(LOOKALIKE) for r in lack}
            extra = sorted({t for t in re.findall(r"_([0-9A-Z]{5,})_", "|".join(certs))
                            if t.translate(LOOKALIKE) not in typo and not any(has_sn(r["sn"], [f"_{t}_"]) for r in rows)})
            if extra:
                items.append({"sn": "", "model": "", "why": f"另有 {len(extra)} 个证书的 SN 不在 DUT 清单里：{', '.join(extra[:12])}"
                              f"{' …' if len(extra) > 12 else ''}——DUT 清单可能没更新或填错"})
            steps.append(step("05 证书", miss, txt, f"PASS 板卡缺证书 {len(lack)} 台" + (f"（另 {fnote}）" if fnote else ""), cert_dir, items))
    else:
        steps.append(step("05 证书", "ok" if certs else miss, f"{len(certs)} 个文件", "" if certs else "05 Cal cert 为空", cert_dir))
    steps.append(content_step(folder, "06", miss))

    arch = next((archive[n] for n in nums if n in archive), None)
    if arch is None:
        steps.append(step("SharePoint 归档", "warn" if ready else "wait", "未归档",
                          "Records Management 里还没有这个 OSS 文件夹", archive.get("_root")))
    else:
        a_names = {n.upper() for n in files_under(arch / "05 Cal cert")}
        # only PDF certificates must be archived; raw data (.csv) and drafts (.doc) are optional
        gap = [n for n in cert_files if n.upper() not in a_names and n.lower().endswith(".pdf")]
        other = sum(n.upper() not in a_names and not n.lower().endswith(".pdf") for n in cert_files)
        if gap:
            steps.append(step("SharePoint 归档", "fail" if ready else "wait", f"差 {len(gap)}",
                              f"SharePoint 比服务器少 {len(gap)} 个 PDF 证书", arch / "05 Cal cert",
                              [{"sn": "", "model": "", "why": n} for n in sorted(gap)]))
        else:
            steps.append(step("SharePoint 归档", "ok", "一致", arch.parent.name
                              + (f"（另有 {other} 个非 PDF 文件未归档，不要求）" if other else ""), arch))
    steps.append(ni_step(cert_files, ni, miss, [r["sn"] for r in rows if "fail" in r["status"].lower()]))
    return {**base, "steps": steps, "planned": planned, "folder": folder.name}


SO_URL = "https://apex.natinst.com/apexp/f?p=123:12"


def so_step(nums: list[str], job: dict, so: tuple, ready: bool) -> dict:
    """APEX '114. CSC Onsite Open Order' lists open onsite SOs; a row mentioning this OSS number means it is not closed."""
    checked, rows = so
    if checked is None:
        return step("SO 关单", "wait", "未查", "还没有抓取过 APEX 114. CSC Onsite Open Order", SO_URL)
    hits = [r for r in rows if set(nums) & oss_in(r)]
    if not hits:
        return step("SO 关单", "ok", "已关", f"APEX 开放订单里没有这个 OSS（{checked.astimezone():%m-%d %H:%M} 查询）", SO_URL)
    items = [{"sn": r.get("SO#", ""), "model": r.get("Service Status", ""),
              "why": " · ".join(filter(None, [r.get("Customer"), r.get("Assigned Tech"), r.get("Status Comment")]))} for r in hits]
    st = "fail" if ready and job.get("section") == "completed" else "wait"
    return step("SO 关单", st, f"未关 {len(hits)}", f"APEX 里还有 {len(hits)} 个开放的 onsite SO", SO_URL, items)


NI_URL = "https://sine.ni.com/apps/utf8/nical.main"
NI_CACHE = L.ROOT / ".local" / "cache" / "ni_certs.json"
# '<customer>_<SN>_<Weekday>, <Month> <d>, <yyyy> <hh-mm-ss>.pdf' (NI cal executive naming); third-party certs don't match
CERT_RE = re.compile(r"_([0-9A-Z]{5,})_(?:As Found.*?As Left Date- )?(?:[A-Za-z]+, )?([A-Za-z]+ \d{1,2}, \d{4}|\d{1,2} [A-Za-z]+, \d{4})")
NI_JS = """async (sns) => Promise.all(sns.map(async sn => {
  const sid = document.querySelector('input[name=session_id]')?.value || '';
  const r = await fetch(location.href, {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
    body: new URLSearchParams({session_id: sid, serial_number: sn}).toString()});
  return [sn, r.status, await r.text()];
}))"""


def cert_sn_dates(names: list[str]) -> dict[str, date]:
    """SN -> newest certificate date, from NI-format certificate PDF names."""
    out = {}
    for n in names:
        m = n.lower().endswith(".pdf") and CERT_RE.search(n)
        if not m:
            continue
        for fmt in ("%B %d, %Y", "%d %B, %Y"):
            try:
                d = datetime.strptime(m.group(2), fmt).date()
                break
            except ValueError:
                d = None
        if d and (m.group(1).upper() not in out or d > out[m.group(1).upper()]):
            out[m.group(1).upper()] = d
    return out


class NiSite:
    """NI online certificate lookup (sine.ni.com Instrument Certificate Generator), read-only.
    The site sits behind a Cloudflare check that only a visible browser passes, so Edge runs headed but off-screen
    with a persistent profile. Lookups run in-page (fetch) 8 at a time; confirmed results are cached for good,
    unconfirmed ones are re-queried after 12 hours."""

    def __init__(self, enabled: bool = True):
        self.enabled, self.error, self._pw, self._ctx, self._page = enabled, "", None, None, None
        self.cache = json.loads(NI_CACHE.read_text(encoding="utf-8")) if NI_CACHE.exists() else {}

    def _open(self):
        from playwright.sync_api import sync_playwright
        import time
        self._pw = sync_playwright().start()
        prof = L.ROOT / ".local" / "cache" / "ni_profile"
        prof.mkdir(parents=True, exist_ok=True)
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(prof), headless=False, channel="msedge", ignore_default_args=["--enable-automation"],
            args=["--disable-blink-features=AutomationControlled", "--window-position=-32000,-32000"])
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._page.goto(NI_URL, wait_until="load", timeout=90000)
        for _ in range(60):  # Cloudflare challenge page reloads itself into the form
            try:
                if self._page.locator("input[name=serial_number]").count():
                    return
            except Exception:
                pass
            time.sleep(1)
        raise RuntimeError("NI 网站没有通过 Cloudflare 验证")

    def lookup(self, want: dict[str, date]) -> None:
        if not self.enabled or self.error:
            return
        now = datetime.now()
        todo = [sn for sn, d in want.items()
                if sn not in self.cache or (not self.matches(self.cache[sn], d)
                                            and now - datetime.fromisoformat(self.cache[sn]["at"]) > timedelta(hours=12))]
        if not todo:
            return
        for attempt in (1, 2):
            try:
                if self._page is None:
                    self._open()
                self._query(todo, now)
                self.error = ""
                break
            except Exception as e:  # site down / blocked: report it on the step, don't fail the whole check
                self.error = str(e).splitlines()[0][:200]
                self.close()  # first Cloudflare pass on a cold profile sometimes stalls; retry with a fresh window
        NI_CACHE.parent.mkdir(parents=True, exist_ok=True)
        NI_CACHE.write_text(json.dumps(self.cache, ensure_ascii=False, indent=0), encoding="utf-8")

    def _query(self, todo: list[str], now: datetime) -> None:
        for i in range(0, len(todo), 8):
            for sn, status, html in self._page.evaluate(NI_JS, [s for s in todo[i:i + 8] if s not in self.cache
                                                               or self.cache[s]["at"] != now.isoformat(timespec="seconds")]):
                if status != 200 or "Just a moment" in html:
                    raise RuntimeError(f"NI 网站返回 {status}")
                m = re.search(r"Calibration Date.*?(\d{2}-[A-Z]{3}-\d{2})", html, re.S)
                part = re.search(r"Part Number[\s&nbsp;]*([0-9A-Z-]+)", html)
                self.cache[sn] = {"date": datetime.strptime(m.group(1), "%d-%b-%y").date().isoformat() if m else None,
                                  "part": part.group(1) if part else "", "at": now.isoformat(timespec="seconds")}
        NI_CACHE.write_text(json.dumps(self.cache, ensure_ascii=False, indent=0), encoding="utf-8")

    @staticmethod
    def matches(hit: dict, cert: date) -> bool:
        # same day (±1 for the US-side date) or a newer calibration already on the site
        return bool(hit.get("date")) and date.fromisoformat(hit["date"]) >= cert - timedelta(days=1)

    def close(self):
        try:
            if self._ctx:
                self._ctx.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._pw = self._ctx = self._page = None


def ni_step(cert_files: list[str], ni: NiSite, miss: str, fail_sns: list[str]) -> dict:
    want = cert_sn_dates(cert_files)
    # boards that failed calibration get no certificate upload, even if a (fail) report sits in 05 Cal cert
    skipped = [sn for sn in want if any(has_sn(f, [f"_{sn}_"]) for f in fail_sns)]
    for sn in skipped:
        del want[sn]
    fnote = f"（{len(skipped)} 台 fail 不上传，未核对：{'、'.join(skipped)}）" if skipped else ""
    if not want and skipped:
        return step("NI 网站", "ok", "无需上传", fnote.strip("（）"), NI_URL)
    if not want:
        return step("NI 网站", "ok", "不适用", "05 Cal cert 里没有 NI 格式的证书（客户名_SN_日期），不查网站", NI_URL)
    if not ni.enabled:
        return step("NI 网站", "wait", "未查", "本次运行跳过了 NI 网站核对", NI_URL)
    ni.lookup(want)
    found = {sn: ni.cache.get(sn) for sn in want}
    unknown = [sn for sn, h in found.items() if h is None]
    if unknown:
        return step("NI 网站", "warn", "查不了", f"NI 网站暂时查不了（{ni.error or '未知原因'}），{len(unknown)} 张证书未核对", NI_URL)
    bad = []
    for sn, d in sorted(want.items()):
        h = found[sn]
        if not NiSite.matches(h, d):
            why = (f"网站查不到这个 SN（证书日期 {d}）" if not h["date"]
                   else f"网站上的校准日期是 {h['date']}，证书是 {d}，新证书还没上传")
            bad.append({"sn": sn, "model": h.get("part", ""), "why": why})
    ok = len(want) - len(bad)
    if not bad:
        return step("NI 网站", "ok", f"{ok}/{len(want)}", f"{len(want)} 张证书的 SN 和日期都和 NI 网站一致{fnote}", NI_URL)
    return step("NI 网站", miss, f"{ok}/{len(want)}",
                f"{len(bad)} 张证书在 NI 网站上没有对上（SN + 校准日期）{fnote}", NI_URL, bad)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fy", type=int, default=current_fy(date.today()))
    ap.add_argument("--dry", action="store_true", help="print results, do not store")
    ap.add_argument("--grace-days", type=int, default=5, help="days after the job's end date before missing items are flagged")
    ap.add_argument("--no-ni", action="store_true", help="skip the NI website certificate lookup")
    a = ap.parse_args()
    L.load_env()
    server_root = Path(os.environ.get("ONSITE_SERVER_ROOT", SERVER_ROOT))
    if not server_root.is_dir():
        print(f"onsite server not reachable: {server_root}", file=sys.stderr)
        return 1
    server = index_folders(server_root)
    archive = {}
    for root in sorted(L.onedrive_root().glob(ARCHIVE_GLOB)):
        archive.update(index_folders(root))
        archive["_root"] = root  # newest year's archive, linked when a job is not archived yet
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    import psycopg
    with psycopg.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(ONSITE_SQL, (f"onsite:FY{a.fy}:%",))
            jobs = [c for (c,) in cur.fetchall() if c["section"] in ("completed", "progress")]
        so = load_open(conn)
        results = []
        ni = NiSite(enabled=not a.no_ni)
        folder_planned = {}
        for job in jobs:
            d = next((server[n] for n in oss_numbers(job.get("oss", "")) if n in server), None)
            if d is not None:
                folder_planned[d] = folder_planned.get(d, 0) + sum(
                    v for v in (job.get("boards") or {}).values() if isinstance(v, (int, float)))
        try:
            for job in sorted(jobs, key=lambda j: j.get("start") or "9999"):
                r = check_job(job, server, archive, cache, folder_planned, server_root, date.today(), a.grace_days, ni)
                ready = bool(r.get("ready_on")) and date.today() >= date.fromisoformat(r["ready_on"])
                r["steps"].append(so_step(oss_numbers(job.get("oss", "")), job, so, ready))
                same = next((x for x in results if r.get("folder") and x.get("folder") == r["folder"]), None)
                if same:  # one folder covers several schedule rows (e.g. OSS-107269&107265): show it once
                    same["customer"] += " / " + job["customer"]
                    same["oss"] += " " + job.get("oss", "")
                    continue
                worst = max((s["status"] for s in r["steps"]), key=RANK.get)
                results.append({"oss": job.get("oss", ""), "customer": job["customer"], "who": job.get("who", ""),
                                "section": job["section"], "start": job.get("start"), "end": job.get("end"), "status": worst, **r})
        finally:
            ni.close()
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        if a.dry:
            for r in results:
                print(r["status"].upper().ljust(4), r["customer"][:22].ljust(22), " | ".join(f"{s['name']}:{s['status']}:{s['text']}" for s in r["steps"]))
            return 0
        run = L.Run(conn, "onsite_check", "filesystem", "Onsite close-out checklist (server folder, DUT list, certs, SharePoint, NI website)",
                    {"fy": a.fy, "server": str(server_root)})
        for r in results:
            key = r["oss"].split(" ")[0] or f"{r['customer']}|{r['start']}"
            run.stats["records"] += 1
            try:
                with conn.transaction(), conn.cursor() as cur:
                    run.version(cur, f"onsitecheck:FY{a.fy}:{key}", r)
            except Exception as e:
                run.error(e, key)
        print(json.dumps(run.finish()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
