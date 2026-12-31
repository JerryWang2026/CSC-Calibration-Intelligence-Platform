import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main

sys.path.insert(0, str(Path(__file__).resolve().parent))
import report  # noqa: E402


class CustomerTatTests(unittest.TestCase):
    def test_working_day_threshold_and_invalid_dates(self):
        today = date(2026, 12, 22)  # Tuesday
        self.assertEqual(report.customer_tat(date(2026, 12, 22), today), ("0", False))
        self.assertEqual(report.customer_tat(date(2026, 12, 18), today), ("2", False))  # weekend skipped
        self.assertEqual(report.customer_tat(date(2026, 12, 17), today), ("3", False))
        self.assertEqual(report.customer_tat(date(2026, 12, 16), today), ("4 · 预警", True))
        self.assertEqual(report.customer_tat(None, today), ("未填", False))
        self.assertEqual(report.customer_tat(date(2026, 12, 23), today), ("日期异常", False))

    def test_allowance_holidays_skip_group_only_days(self):
        hol = report.statutory_holidays([2026])
        self.assertIn(date(2026, 10, 1), hol)  # 国庆节 is subtracted from travel days
        for d in (date(2026, 3, 8), date(2026, 5, 4), date(2026, 6, 1), date(2026, 8, 1)):
            self.assertNotIn(d, hol)  # group-only holidays and 补假 are paid as normal days

    def test_china_statutory_holidays_and_makeup_days(self):
        # National Day 10-01..10-07 off; Saturday 10-10 is a make-up working day
        self.assertEqual(report.customer_tat(date(2026, 9, 30), date(2026, 10, 12)), ("4 · 预警", True))
        # 六一儿童节 is a half day for children only: a normal working day
        self.assertEqual(report.customer_tat(date(2026, 5, 29), date(2026, 6, 1)), ("1", False))

    def render_dashboard(self, safety=None):
        now = datetime(2026, 12, 22, 12).astimezone()
        cust = [
            {"key": f"SO:{i}", "model": "NI-9219", "sn": str(i), "pn": "pn",
             "customer": "customer", "status": "open", "dtg": 3.88,
             "dock": dock, "due": now + timedelta(days=1), "state": "open"}
            for i, dock in enumerate((date(2026, 12, 17), date(2026, 12, 16),
                                      None, date(2026, 12, 23)))
        ]
        summary = {k: 0 for k in ("sendNow", "chase", "track", "book", "bookOs", "active")}
        summary["schedule"] = []
        summary["safety"] = safety
        quality = {k: [] for k in ("active_blank", "missing_due", "dup_id", "bad_date",
                                   "sent_future", "stale_sent", "note_deactive")}
        quality["missing_id"] = 0
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(report.M, "read_log", return_value=[]), \
             patch.dict(os.environ, {"CSC_REFRESH_RUN_ID": ""}):
            output = Path(temp_dir) / "dashboard.html"
            report.write_html(output, now, cust, [], [], summary, quality, 30)
            return output.read_text(encoding="utf-8")

    def test_safety_snapshot_and_failed_sync_are_visible(self):
        state = {"snapshot": {"at": "2026-12-22T12:00:00+08:00",
                              "incomplete": [["Investigation", "<unsafe>"]],
                              "complete": [["Action", "Done"], ["Action", "Done 2"]]},
                 "last_attempt": {"ok": False}}
        doc = self.render_dashboard(state)
        self.assertIn("<h2>安全 KPI</h2>", doc)
        self.assertIn("最近同步失败，数据可能过期", doc)
        self.assertIn("&lt;unsafe&gt;", doc)
        self.assertIn('go(\'d-safety-open\',\'\')', doc)
        self.assertIn('go(\'d-safety-done\',\'\')', doc)
        self.assertIn('安全：已完成任务</span><b>2', doc)

    def test_safety_missing_snapshot_is_not_zero(self):
        doc = self.render_dashboard()
        self.assertIn("尚未同步，请登录 Cority", doc)
        self.assertIn("尚无 Cority 数据", doc)
        self.assertIn('安全：未完成任务</span><b>—', doc)

    def test_dashboard_shows_tat_without_changing_dtg(self):
        doc = self.render_dashboard()
        self.assertIn(">TAT(工作日)</th>", doc)
        self.assertIn("<td class='tat' data-dock='2026-12-17'>3</td>", doc)
        self.assertIn("<td class='tat red' data-dock='2026-12-16'>4 · 预警</td>", doc)
        self.assertIn("<td class='tat' data-dock=''>未填</td>", doc)
        self.assertIn("<td class='tat' data-dock='2026-12-23'>日期异常</td>", doc)
        self.assertEqual(doc.count(">3.88</td>"), 4)

    def test_open_dashboard_recalculates_tat_after_date_changes(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required to exercise dashboard JavaScript")
        doc = self.render_dashboard()
        script = "function updateTat(){" + doc.split("function updateTat(){", 1)[1].split(
            "updateTat();setInterval(updateTat,60000);", 1
        )[0] + "updateTat();"
        harness = r"""
const vm = require('vm');
const source = require('fs').readFileSync(0, 'utf8');
const cells = ['2026-12-17', '2026-12-18', '', '2026-12-24', '2026-09-30'].map(dock => ({
  dataset: {dock}, textContent: '', red: false,
  classList: {
    toggle(name, on) { this.owner.red = on; },
    remove(name) { this.owner.red = false; }
  }
}));
cells.forEach(cell => { cell.classList.owner = cell; });
class Clock extends Date {
  constructor(...args) { super(...(args.length ? args : [2026, 11, 23, 12])); }
}
vm.runInNewContext(source, {
  Date: Clock,
  document: {querySelectorAll: selector => cells}
});
console.log(JSON.stringify(cells.map(cell => [cell.textContent, cell.red])));
"""
        result = subprocess.run(
            [node, "-e", harness], input=script, text=True,
            capture_output=True, check=True,
        )
        python_long = report.customer_tat(date(2026, 9, 30), date(2026, 12, 23))
        self.assertEqual(json.loads(result.stdout), [
            ["4 · 预警", True], ["3", False], ["未填", False], ["日期异常", False], [python_long[0], python_long[1]]
        ])

    @unittest.skipUnless(sys.platform == "win32", "requires local Edge")
    def test_local_edge_shows_refresh_status_and_loads_new_report(self):
        edge = main.edge_browser()
        if edge is None:
            self.skipTest("Edge is not registered")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        doc = self.render_dashboard().replace("setInterval(pollRefresh,5000)", "setInterval(pollRefresh,150)")
        with tempfile.TemporaryDirectory() as temp_dir, patch.object(main, "ROOT", Path(temp_dir)):
            reports = Path(temp_dir) / ".local" / "reports"
            reports.mkdir(parents=True)
            dashboard = reports / "dashboard.html"
            dashboard.write_text(doc, encoding="utf-8")
            now = datetime.now().astimezone().isoformat()
            status = {"id": "test-run", "state": "running", "started": now,
                      "finished": None, "failed": [], "generated": False}
            main.write_refresh_status(status)
            with sync_playwright() as p:
                browser = p.chromium.launch(executable_path=edge, headless=True)
                try:
                    page = browser.new_page()
                    page.goto(dashboard.as_uri())
                    page.wait_for_function("document.querySelector('#refresh-state').textContent.includes('正在刷新')")
                    dashboard.write_text(doc.replace('data-refresh-run=""', 'data-refresh-run="test-run"'), encoding="utf-8")
                    status.update(state="success", finished=now, generated=True)
                    main.write_refresh_status(status)
                    page.wait_for_function(
                        "document.querySelector('main').dataset.refreshRun === 'test-run' && "
                        "document.querySelector('#refresh-state').textContent.includes('最近刷新完成')"
                    )
                    page.evaluate("rf()")
                    page.wait_for_timeout(500)
                    self.assertIn("正在启动刷新", page.locator("#refresh-state").inner_text())
                    status.update(id="failed-run", state="failed", failed=["customer_apex"], generated=False)
                    main.write_refresh_status(status)
                    page.wait_for_function("document.querySelector('#refresh-state').textContent.includes('刷新未完成')")
                    self.assertIn("客户 APEX", page.locator("#refresh-state").inner_text())
                    self.assertEqual(page.locator("main").get_attribute("data-refresh-run"), "test-run")
                    old = (datetime.now().astimezone() - timedelta(hours=2)).isoformat()
                    status.update(id="stale-run", state="running", started=old)
                    main.write_refresh_status(status)
                    page.wait_for_function("document.querySelector('#refresh-state').textContent.includes('状态未确认')")
                finally:
                    browser.close()


if __name__ == "__main__":
    unittest.main()
