"""Problem history from the stored check results: what each check run found, what was new, what got resolved.

Every onsite_check / qing_so_check run stores the full result of every job (source_record_presence points each run at
the record version it saw), so the history can be rebuilt run by run. A problem is one (job, check item) pair with
status warn/fail, or one SN Qing calibrated that has no Onsite SO. It opens at the first run that shows it and is
resolved at the first later run of the same check that no longer shows it.
"""
import re
from datetime import datetime

CHECKS = {"onsite_check": "现场收尾", "qing_so_check": "Qing SO"}
QING_ITEM = "Qing SO 缺失"
RENAMED = {"DUT 清单": "02 DUT 清单"}  # older runs used other step names

HISTORY_SQL = """
SELECT r.id, s.code, r.started_at, rr.source_locator, v.content
FROM ingestion_run r
JOIN data_source s ON s.id = r.data_source_id
JOIN source_record_presence p ON p.ingestion_run_id = r.id
JOIN raw_source_record rr ON rr.id = p.raw_source_record_id
JOIN source_record_version v ON v.id = p.source_record_version_id
WHERE s.code IN ('onsite_check', 'qing_so_check') AND r.status LIKE 'completed%%' AND r.started_at >= %s
ORDER BY r.id
"""


def oss_tokens(text: str) -> set[str]:
    return set(re.findall(r"1\d{5}", text or ""))


def problems_of(code: str, locator: str, c: dict) -> list[dict]:
    if code == "onsite_check":
        base = {"job": locator, "oss": c.get("oss", "").split(" ")[0], "customer": c.get("customer", ""),
                "who": c.get("who", ""), "check": CHECKS[code]}
        out = []
        for s in c.get("steps") or []:
            if s.get("status") not in ("warn", "fail"):
                continue
            msg = s.get("msg") or s.get("text") or ""
            items = [{"sn": i.get("sn", ""), "model": i.get("model", ""), "why": i.get("why", "")} for i in s.get("items") or []]
            item = RENAMED.get(s["name"], s["name"])
            out.append({**base, "key": f"{locator}|{item}", "item": item, "status": s["status"], "msg": msg, "items": items})
        return out
    if locator.startswith("qing-so:missing:"):
        sn = c.get("sn") or locator.rsplit(":", 1)[-1]
        return [{"job": locator, "key": locator, "check": CHECKS[code], "item": QING_ITEM, "status": "fail",
                 "oss": c.get("oss", ""), "customer": c.get("customer", ""), "who": "Qing",
                 "msg": f"SN {sn}{' (' + c['model'] + ')' if c.get('model') else ''} 在 SLA 里没有 Onsite SO", "items": []}]
    return []


def load_history(conn, since: datetime) -> list[dict]:
    """Check runs in time order: {id, code, at, jobs: set of locators, problems: {key: problem}}."""
    runs = {}
    with conn.cursor() as cur:
        cur.execute(HISTORY_SQL, (since.astimezone(),))
        for rid, code, started, locator, content in cur.fetchall():
            r = runs.setdefault(rid, {"id": rid, "code": code, "at": started.astimezone().replace(tzinfo=None),
                                      "jobs": set(), "problems": {}, "unverified": set()})
            r["jobs"].add(locator)
            if locator.startswith("qing-so:unverified:"):  # this job's SNs were not checked in this run
                r["unverified"].update(oss_tokens((content or {}).get("oss", "")))
            for p in problems_of(code, locator, content or {}):
                r["problems"][p["key"]] = p
    return sorted(runs.values(), key=lambda r: (r["at"], r["id"]))


def mark_glitches(history: list[dict]) -> None:
    """A run that suddenly flags most jobs and whose flags are almost all gone in the next run (e.g. the server share
    was briefly unreachable) is a glitch, not a set of real problems: it is shown but left out of the history."""
    by_code = {}
    for r in history:
        by_code.setdefault(r["code"], []).append(r)
        r["glitch"] = False
    for runs in by_code.values():
        for prev, r, nxt in zip([None] + runs, runs, runs[1:] + [None]):
            if prev is None or nxt is None:
                continue
            new = set(r["problems"]) - set(prev["problems"])
            jobs = {r["problems"][k]["job"] for k in new}
            gone = new - set(nxt["problems"])
            if len(new) >= 5 and len(jobs) * 2 >= max(len(r["jobs"]), 1) and len(gone) >= 0.8 * len(new):
                r["glitch"] = True


def timeline(history: list[dict]) -> list[dict]:
    """Annotate each run with new / resolved / open problems; returns every problem (issue) ever seen."""
    mark_glitches(history)
    issues, open_ = [], {}
    first_run = set()
    for r in history:
        r["new"], r["resolved"], r["baseline"] = [], [], False
        if r["glitch"]:
            r["open"] = list(open_.get(r["code"], {}).values())
            continue
        prev = open_.setdefault(r["code"], {})
        r["baseline"] = r["code"] not in first_run  # first run on record: problems existed before, not 'new'
        first_run.add(r["code"])
        for key, p in r["problems"].items():
            if key in prev:
                prev[key].update(last=r["at"], status=p["status"], msg=p["msg"], items=p["items"], who=p["who"], customer=p["customer"],
                                 worst="fail" if "fail" in (p["status"], prev[key]["worst"]) else "warn")
            else:
                issue = {**p, "first": r["at"], "last": r["at"], "resolved": None, "how": "", "worst": p["status"],
                         "before_records": r["baseline"]}
                prev[key] = issue
                issues.append(issue)
                r["new"].append(issue)
        for key in [k for k in prev if k not in r["problems"]]:
            if oss_tokens(prev[key]["oss"]) & r.get("unverified", set()):
                continue  # not checked this time: still open, not resolved
            issue = prev.pop(key)
            issue["resolved"] = r["at"]
            issue["how"] = "已解决" if issue["job"] in r["jobs"] or issue["item"] == QING_ITEM else "不再检查（任务已移出排班或跨财年）"
            r["resolved"].append(issue)
        r["open"] = list(prev.values())
    return issues
