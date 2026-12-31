import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import findings as F  # noqa: E402
import runlog as R  # noqa: E402

NOW = datetime(2026, 12, 28, 15, 0)


class RunLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, text, encoding="utf-8"):
        p = self.dir / name
        p.write_bytes(text.encode(encoding) if isinstance(text, str) else text)
        return p

    def test_successful_run_with_collector_results(self):
        p = self.write("run-20261228-141721-81760.log", "\n".join([
            "14:17:21 start: trigger=manual args=--open",
            "14:17:21 == customer_apex",
            '{"rows": 2, "new_versions": 2, "unchanged": 0, "errors": 0, "run_id": 402}',
            "Warning: Ignoring extra certs from `x.pem`, load failed",
            "14:18:00 ok: customer_apex",
            "14:18:00 == standards",
            '{"skipped": "file unchanged since last run"}',
            "14:18:01 ok: standards",
            "14:20:28 done, failed steps: 0", ""]))
        r = R.parse_run(p, NOW)
        self.assertEqual((r["state"], r["trigger"]), ("ok", "manual"))
        self.assertEqual([s["summary"] for s in r["steps"]], ["行 2 · 新增/变更 2", "文件没变，跳过"])
        self.assertEqual(R.dur(r["steps"][0]["start"], r["steps"][0]["end"]), "39秒")
        self.assertFalse(any("Ignoring extra certs" in s for s in r["raw"]))

    def test_failed_step_and_skipped_report(self):
        p = self.write("run-20261223-100446-74808.log", "\n".join([
            "10:04:46 == onsite_check",
            "onsite server not reachable: \\\\cn-sha-mfgtest\\csc",
            "10:04:50 FAILED: onsite_check: exit code 1",
            "10:04:50 SKIPPED: report; keeping the previous dashboard after refresh errors",
            "10:04:50 done, failed steps: 1", ""]))
        r = R.parse_run(p, NOW)
        self.assertEqual(r["state"], "fail")
        self.assertEqual(r["trigger"], "manual?")
        self.assertEqual(r["steps"][0]["error"], "exit code 1")
        self.assertIn("not reachable", r["steps"][0]["summary"])
        self.assertEqual(r["steps"][1]["state"], "skip")
        self.assertEqual(r["steps"][1]["summary"], "前面步骤出错，保留上一版看板")

    def test_old_logs_mix_utf16_and_utf8_lines(self):
        data = (b"\xff\xfe" + "08:30:04 == standards\r\n".encode("utf-16-le")
                + '{"records": 711, "errors": 0}\r\n'.encode()
                + "08:30:07 ok: standards\r\n08:30:07 done, failed steps: 0\r\n".encode("utf-16-le"))
        r = R.parse_run(self.write("run-20261201-083002.log", data), NOW)
        self.assertEqual((r["state"], r["trigger"]), ("ok", "scheduled?"))
        self.assertEqual(r["steps"][0]["summary"], "记录 711")

    def test_interrupted_and_blocked_runs(self):
        cut = self.write("run-20261210-092148.log", "09:21:48 == customer_apex\n")
        self.assertEqual(R.parse_run(cut, NOW)["state"], "cut")
        blocked = self.write("run-20261210-092609.log", "09:26:09 Refresh already running; this run will not start\n")
        self.assertEqual(R.parse_run(blocked, NOW)["state"], "blocked")

    def test_page_lists_runs_and_mails_of_the_past_year_only(self):
        self.write("run-20261228-083003-1.log", "08:30:03 == report\n08:30:05 ok: report\n08:30:05 done, failed steps: 0\n")
        self.write("run-20251201-083003-1.log", "08:30:03 == report\n08:30:05 ok: report\n08:30:05 done, failed steps: 0\n")
        self.write("onsite_mail.log", "2026-12-28 14:12:22 screenshot OSS-107236: card not on dashboard\n")
        mails = [{"oss": "107236", "customer": "Nokia Samina Kunshan", "to": ["Wantao, Chang"], "tag": "CSC-107236-1",
                  "created": "2026-12-28T14:38:49", "sent": "2026-12-28T14:38:58"},
                 {"oss": "107145", "customer": "Maxscend TFME", "to": ["Qing"], "tag": "CSC-107145-1",
                  "created": "2026-12-28T14:11:00", "sent": None}]
        doc = R.write_logs(self.dir, mails, now=NOW, log_dir=self.dir).read_text(encoding="utf-8")
        self.assertIn("刷新 1 次", doc)
        self.assertIn("邮件已发送 → Wantao, Chang", doc)
        self.assertIn("邮件草稿未发出", doc)
        self.assertIn("card not on dashboard", doc)
        self.assertNotIn("2025-12-01", doc)


class FindingsTests(unittest.TestCase):
    @staticmethod
    def check(rid, at, jobs, code="onsite_check"):
        """jobs: {locator: {step name: status}}"""
        problems = {}
        for loc, steps in jobs.items():
            c = {"oss": loc, "customer": f"C{loc}", "who": "Wantao",
                 "steps": [{"name": n, "status": s, "msg": f"{n} msg", "items": []} for n, s in steps.items()]}
            problems.update({p["key"]: p for p in F.problems_of(code, loc, c)})
        return {"id": rid, "code": code, "at": datetime(2026, 12, 1, 8) + timedelta(days=at), "jobs": set(jobs), "problems": problems}

    def test_new_resolved_and_baseline(self):
        h = [self.check(1, 0, {"A": {"05 证书": "fail"}, "B": {}}),
             self.check(2, 1, {"A": {"05 证书": "fail", "NI 网站": "warn"}, "B": {"01 发货清单": "wait"}}),
             self.check(3, 2, {"A": {"NI 网站": "warn"}, "B": {}})]
        issues = F.timeline(h)
        self.assertTrue(h[0]["baseline"])
        self.assertEqual([i["item"] for i in h[1]["new"]], ["NI 网站"])  # 'wait' is not a problem yet
        self.assertEqual([(i["item"], i["how"]) for i in h[2]["resolved"]], [("05 证书", "已解决")])
        self.assertEqual(len(issues), 2)
        self.assertEqual(issues[0]["resolved"], h[2]["at"])
        self.assertIsNone(issues[1]["resolved"])

    def test_problem_of_a_job_no_longer_checked(self):
        h = [self.check(1, 0, {"A": {"05 证书": "fail"}}), self.check(2, 1, {"B": {}})]
        F.timeline(h)
        self.assertTrue(h[1]["resolved"][0]["how"].startswith("不再检查"))

    def test_server_glitch_run_is_left_out(self):
        jobs = "ABCDEF"
        ok = {j: {} for j in jobs}
        bad = {j: {"01 发货清单": "fail", "03 标准核查": "fail"} for j in jobs}
        h = [self.check(1, 0, {**ok, "A": {"NI 网站": "warn"}}), self.check(2, 1, bad), self.check(3, 2, {**ok, "A": {"NI 网站": "warn"}})]
        issues = F.timeline(h)
        self.assertTrue(h[1]["glitch"])
        self.assertEqual([(i["item"], i["resolved"]) for i in issues], [("NI 网站", None)])  # not reopened by the glitch

    def test_qing_sn_of_an_unverified_job_stays_open(self):
        miss = {"qing-so:missing:1DD42F1": {"sn": "1DD42F1", "oss": "OSS-107265", "customer": "Vanchip"}}
        def qing(rid, at, rows, unverified=()):
            problems = {p["key"]: p for loc, c in rows.items() for p in F.problems_of("qing_so_check", loc, c)}
            return {"id": rid, "code": "qing_so_check", "at": datetime(2026, 12, 1) + timedelta(days=at),
                    "jobs": set(rows), "problems": problems, "unverified": set(unverified)}
        h = [qing(1, 0, {}), qing(2, 1, miss), qing(3, 2, {}, {"107265"}), qing(4, 3, miss), qing(5, 4, {})]
        issues = F.timeline(h)
        self.assertEqual(len(issues), 1)  # not resolved by the unverified run, so not reopened as new either
        self.assertEqual(issues[0]["resolved"], h[4]["at"])

    def test_run_shows_what_its_checks_found(self):
        h = [self.check(1, 0, {"A": {}}), self.check(2, 1, {"A": {"02 FM-002 版本": "warn"}})]
        issues = F.timeline(h)
        log = {"id": "run-x", "start": h[1]["at"] - timedelta(minutes=2), "end": h[1]["at"] + timedelta(minutes=2),
               "trigger": "manual", "steps": [], "notes": [], "raw": [], "state": "ok"}
        R.attach_checks([log], h[1:])
        html = R.run_item(log)
        self.assertIn("问题 新增 1 / 解决 0 / 未解决 1", html)
        self.assertIn("02 FM-002 版本", html)
        self.assertEqual(R.attach_checks([], h[:1]), h[:1])  # a check outside any refresh is listed on its own
        self.assertIn('"item": "02 FM-002 版本"', R.issue_rows(issues))


if __name__ == "__main__":
    unittest.main()
