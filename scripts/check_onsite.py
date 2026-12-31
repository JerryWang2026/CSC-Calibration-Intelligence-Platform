"""Onsite close-out checklist (read-only; follows the team's 'onsite checklist' draw.io flow).

  python scripts/check_onsite.py [--fy 2027] [--dry]
For every started job in the onsite record (completed + in progress):
  1 OSS number     the onsite record row carries an OSS number
  2 Server folder  a folder named ...OSS-<n>... exists under the onsite server
  01 / 04 / 06     '01 Shipped equipment', '04 Temp and Humidity', '06 cal data' each hold at least one file
  02 DUT list      '02 DUT equipment list' holds the Daily Report with the calibrated SNs
  CK/FM versions   CK-001 (01), FM-002 Daily Report and FM-003 Failure Report (02, when present) are not older than the
                   revision in force on the job's start date, per the Global template's revision history table
  03 Verify log    '03 Standard verify log' holds at least 3 files (before / during / after)
  05 Cal certs     every SN in the DUT list has a file under '05 Cal cert' (any subfolder)
  NI website     every NI-format cert (customer_SN_date.pdf) and MP300 cert ('<SN> - <serial>_Certificate.pdf',
                 dated by the DUT list's Cal Date) shows the same SN + cal date on sine.ni.com
  SharePoint     the same folder is archived in OneDrive '* TM-GSGC Records Management - <year>' with the same PDF certs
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
import archive_sync  # noqa: E402
from collectlib import copy_open_file  # noqa: E402
from collect_onsite import current_fy  # noqa: E402

SERVER_ROOT = r"\\cn-sha-mfgtest\csc\Calibration onsite activity\02 Non-Napa Cal Certs"
ARCHIVE_GLOB = "*TM-GSGC Records Management - *"
TEMPLATE_DIR = Path.home() / "Emerson" / "TM-GSGC Records Management - Global"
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


def parse_day(text: str) -> str:
    """'2025-10-09 00:00:00' / '09-Oct-25' / '09-Oct-2025' -> '2025-10-09'; '' when not a date."""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%b-%y", "%d-%b-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return ""


def sheet_table(ws) -> tuple[set[str], list[dict]]:
    """(OSS numbers in the sheet's 'Document ID', SN rows under the 'No. | Model | SN | Status | Cal Date' header)."""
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
                        next((i for i, c in enumerate(low) if c == "status"), None), no_i,
                        next((i for i, c in enumerate(low) if c in ("cal date", "calibration date")), None))
            continue
        no = cells[cols[3]] if cols[3] < len(cells) else ""
        if not re.fullmatch(r"\d+(\.0)?", no):
            continue  # page footers / blank rows between printed pages
        get = lambda i: cells[i] if i is not None and i < len(cells) else ""  # noqa: E731
        sn = get(cols[0])
        if sn:
            rows.append({"sn": sn[:-2] if sn.endswith(".0") else sn, "model": get(cols[1]), "status": get(cols[2]),
                         "cal": parse_day(get(cols[4]))})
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


def dut_counts(rows: list[dict]) -> dict:
    counts = {"pass": 0, "fail": 0, "other": 0}
    for row in rows:
        status = str(row.get("status") or "").strip().lower()
        key = "pass" if status in ("pass", "passed") else "fail" if status in ("fail", "failed") else "other"
        counts[key] += 1
    return counts


def dut_file(folder: Path) -> Path | None:
    d = folder / "02 DUT equipment list"
    if not d.is_dir():
        return None
    xs = [f for f in d.iterdir() if f.suffix.lower() in (".xlsx", ".xlsm") and not f.name.startswith("~$")]
    daily = [f for f in xs if "daily report" in f.name.lower() or re.search(r"calibration report", f.name, re.I)]
    return (daily or [f for f in xs if "failure" not in f.name.lower()] or [None])[0]


def step(name, status, text, msg="", path=None, items=None):
    return {"name": name, "status": status, "text": text, "msg": msg, "path": str(path) if path else "", "items": items or []}


# controlled forms: the job's copy must not be older than the revision in force (Global template history) when the job started
FORMS = {"CK-001": "01 CK-001 版本", "FM-002": "02 FM-002 版本", "FM-003": "02 FM-003 版本"}


def rev_text(v) -> str:
    """8 / 8.0 / '8.0' -> '8.0'"""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"{v:.1f}" if float(v).is_integer() else str(v)
    return L.clean(v)


def rev_key(rev: str) -> tuple:
    """'8.0' and '8' compare equal; '10.0' > '9.0'."""
    t = [int(x) for x in re.findall(r"\d+", rev)]
    while len(t) > 1 and t[-1] == 0:
        t.pop()
    return tuple(t)


def history_rows(rows) -> list[tuple[date, str]]:
    """(date, revision) rows under a 'Date | Revision | ...' header, in table order (last = newest)."""
    out, cols = [], None
    for r in rows:
        cells = list(r)
        low = [L.clean(c).lower() for c in cells]
        if cols is None:
            if "date" in low and "revision" in low:
                cols = (low.index("date"), low.index("revision"))
            continue
        d, rev = (cells[i] if i < len(cells) else None for i in cols)
        if isinstance(d, datetime):
            d = d.date()
        elif not isinstance(d, date):
            d = form_date(L.clean(d))
        if d and rev_key(rev_text(rev)):
            out.append((d, rev_text(rev)))
    return out


def form_date(text: str) -> date | None:
    """Revision table dates are US style: '05/06/2025'."""
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def docx_tables(path: Path) -> list[list[list[str]]]:
    import html
    import zipfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "doc.docx"
        copy_open_file(path, tmp)
        with zipfile.ZipFile(tmp) as z:
            xml = z.read("word/document.xml").decode("utf-8")
    text = lambda frag: html.unescape("".join(re.findall(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>", frag))).strip()  # noqa: E731
    return [[[text(c) for c in re.findall(r"<w:tc>.*?</w:tc>", tr, re.S)] for tr in re.findall(r"<w:tr[ >].*?</w:tr>", tbl, re.S)]
            for tbl in re.findall(r"<w:tbl>.*?</w:tbl>", xml, re.S)]


def revisions(path: Path) -> list[tuple[date, str]]:
    """Document revision history of a CK/FM form (.docx table or the 'Revision History' sheet); [] when absent."""
    suffix, hist = path.suffix.lower(), []
    if suffix == ".docx":
        hist = next((h for h in map(history_rows, docx_tables(path)) if h), [])
    elif suffix in (".xlsx", ".xlsm"):
        import openpyxl
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td) / ("form" + suffix)
            copy_open_file(path, tmp)
            wb = openpyxl.load_workbook(tmp, read_only=True, data_only=True)
            try:
                ws = next((w for w in wb.worksheets if w.title.strip().lower() == "revision history"), None)
                hist = history_rows(ws.iter_rows(values_only=True)) if ws else []
            finally:
                wb.close()
    if hist:
        return hist
    m = re.search(r"Rev\.?\s*(\d+(?:\.\d+)?)", path.stem, re.I)  # old forms: 'CL-0010 ... Rev 2.0.doc'
    return [(date.min, m.group(1))] if m else []


def load_templates(root: Path) -> dict[str, list[tuple[date, str]]]:
    """Global template revision history per form code; [] when the template is missing or unreadable."""
    out = {}
    for code in FORMS:
        f = next((p for p in sorted(root.glob(f"{code}*")) if p.suffix.lower() in (".docx", ".xlsx", ".xlsm")), None)
        try:
            out[code] = revisions(f) if f else []
        except Exception as e:  # noqa: BLE001
            print(f"cannot read template {f}: {e}", file=sys.stderr)
            out[code] = []
    return out


def form_files(folder: Path, code: str) -> list[Path]:
    if code == "CK-001":
        d = subdir(folder, "01", "01 Shipped equipment")
        hit = lambda n: re.search(r"CK-001|check\s*list", n, re.I) and n.lower().endswith((".docx", ".doc"))  # noqa: E731
    else:
        d = folder / "02 DUT equipment list"
        if code == "FM-002":
            f = dut_file(folder)
            return [f] if f else []
        hit = lambda n: re.search(r"FM-003|fail", n, re.I) and n.lower().endswith((".xlsx", ".xlsm"))  # noqa: E731
    if not d.is_dir():
        return []
    return sorted(Path(dp) / n for dp, _, fs in os.walk(d) for n in fs if not n.startswith("~$") and hit(n))


def file_rev(f: Path, cache: dict) -> str:
    """Newest revision in the file's own history table ('' when none), cached by size + mtime."""
    st = f.stat()
    key, fp = f"rev|{f}", f"v2:{st.st_size}:{st.st_mtime_ns}"
    if cache.get(key, {}).get("fp") != fp:
        h = revisions(f)
        cache[key] = {"fp": fp, "rev": h[-1][1] if h else ""}
    return cache[key]["rev"]


def form_step(code: str, files: list[Path], history: list[tuple[date, str]], start: date,
              cache: dict, miss: str, where: Path) -> dict:
    """Template revision check: only a revision older than the one in force on the job's start date is a problem."""
    name = FORMS[code]
    if not history:
        return step(name, "warn", "无模板", f"Global 里读不到 {code} 模板的修订记录")
    if not files:
        if code == "FM-003":
            return step(name, "ok", "无", "没有 Failure Report，不需要检查", where)
        return step(name, miss, "缺文件", f"{where.name} 里没有 {code} 文件", where)
    due_on, due = ([h for h in history if h[0] <= start] or history[:1])[-1]
    latest = history[-1][1]
    bad, revs = [], []
    for f in files:
        try:
            rev = file_rev(f, cache)
        except Exception as e:  # noqa: BLE001 - unreadable form is a finding, not a crash
            bad.append(f"{f.name}：打不开（{e}）")
            continue
        if not rev:
            bad.append(f"{f.name}：没有找到 Revision History 版本号")
        elif rev_key(rev) < rev_key(due):
            bad.append(f"{f.name}：用的是 Rev {rev}，任务开始时（{start}）应使用 Rev {due}（{due_on} 生效）")
        revs.append(rev)
    shown = min((r for r in revs if r), key=rev_key, default="?")
    if bad:
        items = [{"sn": "", "model": "", "why": b} for b in bad] if len(bad) > 1 else []
        return step(name, "warn", f"Rev {shown}", bad[0] if len(bad) == 1 else f"{len(bad)} 个 {code} 文件版本有问题",
                    files[0].parent, items)
    note = f"（Global 现为 Rev {latest}，是任务开始后才更新的）" if rev_key(latest) > rev_key(shown) else ""
    return step(name, "ok", f"Rev {shown}", ", ".join(f.name for f in files) + note, files[0].parent)


def check_job(job: dict, server: dict, archive: dict, cache: dict, folder_planned: dict,
              server_root: Path, today: date, grace: int, ni: "NiSite", forms: dict | None = None, sync=None) -> dict:
    """Missing items only count as problems from <end date + grace days>; before that the job is 准备中 (wait).
    sync(folder, archive folder or None, job ended, oss) -> (archive folder or None, archive_sync result or None)."""
    end = next((job.get(k) for k in ("end", "done_date", "start") if job.get(k)), None)
    ready_on = date.fromisoformat(end[:10]) + timedelta(days=grace) if end else None
    ready = ready_on is not None and today >= ready_on
    miss = "fail" if ready else "wait"
    started = next((job.get(k) for k in ("start", "end", "done_date") if job.get(k)), None)
    started = date.fromisoformat(started[:10]) if started else today

    def form(code, where):
        if forms is not None:
            steps.append(form_step(code, form_files(folder, code), forms.get(code, []), started, cache,
                                   "warn" if ready else "wait", where))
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
    form("CK-001", subdir(folder, "01", "01 Shipped equipment"))

    dut_dir = folder / "02 DUT equipment list"
    f = dut_file(folder)
    rows = []
    if f is None:
        steps.append(step("02 DUT 清单", miss, "缺", "02 DUT equipment list 里没有 Daily Report", dut_dir))
    else:
        st = f.stat()
        key, fp = f"{f}|{','.join(nums)}", f"v4:{st.st_size}:{st.st_mtime_ns}"  # bump v<n> when the parser changes
        if cache.get(key, {}).get("fp") == fp:
            rows = cache[key]["rows"]
        else:
            try:
                rows = read_dut(f, nums)
            except Exception as e:  # unreadable workbook is a finding, not a crash
                steps.append(step("02 DUT 清单", "fail", "打不开", f"{f.name}: {e}", dut_dir))
                return {**base, "steps": steps, "planned": planned, "folder": folder.name,
                        "dut_counts": dut_counts(rows) if rows else None}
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
    if f is not None:
        form("FM-002", dut_dir)
    form("FM-003", dut_dir)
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

    end_day = date.fromisoformat(end[:10]) if end else None
    arch = next((archive[n] for n in nums if n in archive), None)
    res = None
    if sync is not None:
        arch, res = sync(folder, arch, end_day is not None and end_day < today, f"OSS-{nums[0]}")
    steps.append(archive_step(folder, arch, res, steps, ready, miss, forms, started, cache, archive.get("_root")))
    dut_dates = {r["sn"].upper(): date.fromisoformat(r["cal"]) for r in rows if r.get("cal")}
    steps.append(ni_step(cert_files, ni, miss, [r["sn"] for r in rows if "fail" in r["status"].lower()], dut_dates))
    return {**base, "steps": steps, "planned": planned, "folder": folder.name}


def archive_checks(arch: Path, miss: str, forms: dict | None, started: date, cache: dict) -> list[dict]:
    """The folder checks run again on the SharePoint copy."""
    out = [content_step(arch, p, miss) for p in ("01", "03", "04", "06")]
    if dut_file(arch) is None:
        out.append(step("02 DUT 清单", miss, "缺", "02 DUT equipment list 里没有 Daily Report"))
    if forms is not None:
        out += [form_step(code, form_files(arch, code), forms.get(code, []), started, cache, miss, arch)
                for code in FORMS]
    return out


def archive_step(folder: Path, arch: Path | None, res: dict | None, server_steps: list[dict], ready: bool, miss: str,
                 forms: dict | None, started: date, cache: dict, root: Path | None) -> dict:
    """SharePoint archive = an identical copy of the server folder, and the same checks pass on it."""
    name = "SharePoint 归档"
    if arch is None:
        return step(name, "warn" if ready else "wait", "未归档",
                    "Records Management 里还没有这个 OSS 文件夹" + ("" if ready else "，任务结束后自动建档并同步"), root)
    if res is None:
        res = {**archive_sync.plan(folder, arch), "done": [], "errors": [], "dry": True}
    items = [{"sn": "", "model": "", "why": f"本次已同步（{'覆盖' if why == 'changed' else '新增'}）：{rel}"}
             for rel, why in res["done"]]
    left = [(rel, f"复制失败：{err}") for rel, err in res["errors"]]
    if res["dry"]:
        left += [(rel, "SharePoint 上的文件和服务器不一样" if why == "changed" else "SharePoint 上缺这个文件")
                 for rel, why in res["copy"]]
    items += [{"sn": "", "model": "", "why": f"{why}：{rel}"} for rel, why in left]
    items += [{"sn": "", "model": "", "why": f"只在 SharePoint 上（服务器没有，未删除）：{rel}"} for rel in res["extra"]]
    server_ok = {s["name"] for s in server_steps if s["status"] == "ok"}
    differ = [s for s in archive_checks(arch, miss, forms, started, cache) if s["name"] in server_ok and s["status"] != "ok"]
    items += [{"sn": "", "model": "", "why": f"SharePoint 上的 {s['name']}：{s['msg'] or s['text']}"} for s in differ]
    synced = f"本次同步 {len(res['done'])} 个文件" if res["done"] else ""
    if left or differ:
        msg = "，".join(filter(None, [synced, f"SharePoint 和服务器还有 {len(left)} 个文件不一致" if left else "",
                                      f"SharePoint 上 {len(differ)} 项检查没通过" if differ else ""]))
        return step(name, "fail" if ready else "wait", f"差 {len(left) or len(differ)}", msg, arch, items)
    if res["extra"]:
        msg = "，".join(filter(None, [synced, f"SharePoint 上多出 {len(res['extra'])} 个服务器没有的文件"]))
        return step(name, "warn", "多文件", msg, arch, items)
    return step(name, "ok", "一致", "，".join(filter(None, [arch.parent.name, synced])), arch, items)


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


# MP300 certificates (e.g. Infineon Wuxi): 'MP3.22.45.1008 - S24821956A_Certificate.pdf', no date in the name
MP300_RE = re.compile(r"^([0-9A-Z]+(?:\.[0-9A-Z]+)+)\s*-\s*[^_\s]+_Certificate.*\.pdf$", re.I)
NO_DATE = date.min  # MP300 cert whose SN has no Cal Date in the DUT list: only check the SN is on the site


def cert_sn_dates(names: list[str], dut_dates: dict[str, date] | None = None) -> dict[str, date]:
    """SN -> newest certificate date, from NI-format PDF names or MP300 PDF names + the DUT list's Cal Date."""
    out = {}
    for n in names:
        mp = MP300_RE.match(n)
        if mp:
            sn = mp.group(1).upper()
            out[sn] = max(out.get(sn, NO_DATE), (dut_dates or {}).get(sn, NO_DATE))
            continue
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
        if not hit.get("date"):
            return False
        site_date = date.fromisoformat(hit["date"])
        return cert == NO_DATE or site_date >= cert - timedelta(days=1)

    def close(self):
        try:
            if self._ctx:
                self._ctx.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._pw = self._ctx = self._page = None


def ni_step(cert_files: list[str], ni: NiSite, miss: str, fail_sns: list[str],
            dut_dates: dict[str, date] | None = None) -> dict:
    want = cert_sn_dates(cert_files, dut_dates)
    # boards that failed calibration get no certificate upload, even if a (fail) report sits in 05 Cal cert
    skipped = [sn for sn in want if any(has_sn(f, [f"_{sn}_"]) for f in fail_sns)]
    for sn in skipped:
        del want[sn]
    fnote = f"（{len(skipped)} 台 fail 不上传，未核对：{'、'.join(skipped)}）" if skipped else ""
    if not want and skipped:
        return step("NI 网站", "ok", "无需上传", fnote.strip("（）"), NI_URL)
    if not want:
        return step("NI 网站", "ok", "不适用", "05 Cal cert 里没有 NI 格式（客户名_SN_日期）或 MP300 格式（SN - 编号_Certificate）的证书，不查网站", NI_URL)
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
            shown = "DUT 清单没有 Cal Date" if d == NO_DATE else d
            why = (f"网站查不到这个 SN（证书日期 {shown}）" if not h["date"]
                   else f"网站上的校准日期是 {h['date']}，证书是 {d}，新证书还没上传")
            bad.append({"sn": sn, "model": h.get("part", ""), "why": why})
    ok = len(want) - len(bad)
    sn_only = sum(d == NO_DATE for d in want.values())
    if not bad:
        msg = (f"{len(want)} 张证书已核对；其中 {sn_only} 张缺 Cal Date，仅核对 SN"
               if sn_only else f"{len(want)} 张证书的 SN 和日期都和 NI 网站一致")
        return step("NI 网站", "ok", f"{ok}/{len(want)}", f"{msg}{fnote}", NI_URL)
    limited = f"（{sn_only} 张缺 Cal Date，仅核对 SN）" if sn_only else ""
    return step("NI 网站", miss, f"{ok}/{len(want)}",
                f"{len(bad)} 张证书在 NI 网站上没有对上（SN + 校准日期）{limited}{fnote}", NI_URL, bad)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fy", type=int, default=current_fy(date.today()))
    ap.add_argument("--dry", action="store_true", help="print results, do not store and do not copy to SharePoint")
    ap.add_argument("--grace-days", type=int, default=5, help="days after the job's end date before missing items are flagged")
    ap.add_argument("--no-ni", action="store_true", help="skip the NI website certificate lookup")
    ap.add_argument("--no-sync", action="store_true", help="compare with SharePoint but do not copy")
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
    forms = load_templates(Path(os.environ.get("ONSITE_TEMPLATE_DIR", TEMPLATE_DIR)))
    roots = archive_sync.year_roots(L.onedrive_root(), ARCHIVE_GLOB)
    copy_on = not (a.dry or a.no_sync)
    synced = {"files": 0, "errors": 0}

    def sync(folder, arch, ended, oss):
        if arch is None:
            arch = archive_sync.target_for(folder, roots) if ended else None
            if arch is None:
                return None, None
        res = archive_sync.sync(folder, arch, oss, dry=not copy_on)
        synced["files"] += len(res["done"])
        synced["errors"] += len(res["errors"])
        return arch, res
    import psycopg
    with psycopg.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(ONSITE_SQL, (f"onsite:FY{a.fy}:%",))
            jobs = [c for (c,) in cur.fetchall() if c["section"] in ("completed", "progress")]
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
                r = check_job(job, server, archive, cache, folder_planned, server_root, date.today(), a.grace_days, ni, forms, sync)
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
        print(json.dumps({**run.finish(), "synced": synced["files"], "sync_errors": synced["errors"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
