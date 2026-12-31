import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runlog
import report
import workload


def job(**changes):
    return {"section": "completed", "done_date": "2026-12-10", "who": "Alice / Bob",
            "customer": "Example", "oss": "OSS-1", "start": "2026-12-01", "end": "2026-12-09",
            "boards": {"A": 4}, "total_qty": "5", **changes}


def inlab_job(**changes):
    return {"key": "SO:123", "model": "USB-4065", "sn": "SN1", "pn": "PN1",
            "customer": "Example", "status": "Awaiting Calibration", "tat": "1", "dtg": "4.5",
            "dock": "2026-12-10", "date_issue": "", "due": "2026-12-17 10:00",
            "observed": "2026-12-10 10:00", "seen": "2026-12-11 10:00", "current": False, **changes}


class WorkloadTests(unittest.TestCase):
    def test_completion_and_quantity_rules(self):
        today = date(2026, 12, 29)
        row = workload.make_row("2027", "onsite:1", job(), today)
        self.assertEqual((row["date"], row["total"]), ("2026-12-10", 5))
        self.assertEqual(row["people"], ["Alice", "Bob"])
        for value, reason in (("", "缺完成日期"), ("not-a-date", "完成日期格式异常"),
                              ("2026-12-30", "完成日期在未来")):
            with self.subTest(value=value):
                row = workload.make_row("2027", "onsite:1", job(done_date=value, boards={}), today)
                self.assertEqual((row["date"], row["date_issue"]), ("", reason))
        self.assertIsNone(workload.quantity("-1"))
        self.assertIsNone(workload.quantity("1.5"))
        self.assertIsNone(workload.quantity("nan"))

    def test_dut_counts_only_pass_and_fail_statuses(self):
        counts = workload.check_onsite.dut_counts([{"status": "Pass"}, {"status": "Failed"},
                                                   {"status": "Passed"}, {"status": ""}, {"status": "Awaiting"}])
        self.assertEqual(counts, {"pass": 2, "fail": 1, "other": 2})

    def test_load_skips_incomplete_records_and_rejects_missing_versions(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        stamp = datetime(2026, 12, 29, tzinfo=timezone.utc)
        cursor.fetchall.return_value = [("2027", stamp, "one", job()),
                                       ("2027", stamp, "two", job(section="progress"))]
        data = workload.load(conn, date(2026, 12, 29))
        self.assertTrue(data["available"])
        self.assertEqual(len(data["rows"]), 1)
        cursor.fetchall.return_value = [("2027", stamp, "missing", None)]
        with self.assertRaisesRegex(ValueError, "Missing onsite source version"):
            workload.load(conn, date(2026, 12, 29))

    def test_excel_preserves_data_and_never_turns_text_into_formulas(self):
        from openpyxl import load_workbook

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "workload.xlsx"
            row = workload.make_row("2027", "onsite:1", job(customer="=1+1"), date(2026, 12, 29))
            inlab = {"available": True, "first": "2026-12-10", "last": "2026-12-29",
                     "rows": [inlab_job(customer="=1+1")]}
            workload.write_excel(path, {"sources": {"2027": "2026-12-29 10:00"}, "rows": [row], "inlab": inlab})
            wb = load_workbook(path)
            try:
                sheet = wb["Onsite workload"]
                self.assertEqual(sheet["D2"].value, "=1+1")
                self.assertEqual(sheet["D2"].data_type, "s")
                self.assertIsNone(sheet["I2"].value)
                self.assertEqual(sheet["L2"].value, 5)
                self.assertTrue(sheet.auto_filter.ref)
                self.assertEqual(wb["Inlab received"]["E2"].value, "=1+1")
                self.assertEqual(wb["Inlab received"]["E2"].data_type, "s")
                self.assertEqual(wb["Inlab received"]["M2"].value, "Not present; completion unknown")
            finally:
                wb.close()

    def test_inlab_history_uses_latest_observation_without_inventing_completion(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        stamp = datetime(2026, 12, 29, tzinfo=timezone.utc)
        cursor.fetchone.return_value = (stamp, stamp, 9)
        content = {"Org": "CSC", "PN Desc": "USB-4065", "SN": "SN1",
                   "Part Number": "PN1", "Customer": "Example", "Service Status": "Awaiting Calibration"}
        cursor.fetchall.return_value = [
            ("SO:123", content, date(2026, 12, 10), Decimal("4.5"), stamp, stamp, False),
            ("SO:124", content, None, None, stamp, stamp, True),
            ("SO:125", content, date(2026, 12, 30), None, stamp, stamp, True),
        ]
        data = report.load_inlab_workload(conn, date(2026, 12, 29))
        rows = {r["key"]: r for r in data["rows"]}
        self.assertTrue(data["available"])
        self.assertFalse(rows["SO:123"]["current"])
        self.assertEqual(rows["SO:123"]["status"], "Awaiting Calibration")
        self.assertEqual(rows["SO:124"]["date_issue"], "缺 Dock 日期")
        self.assertEqual(rows["SO:125"]["date_issue"], "Dock 日期在未来")
        cursor.fetchall.return_value = [("SO:123", content, None, None, None, stamp, False)]
        with self.assertRaisesRegex(ValueError, "Missing Inlab observation"):
            report.load_inlab_workload(conn, date(2026, 12, 29))

    def test_actual_counts_handle_shared_and_unallocatable_lists(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        stamp = datetime(2026, 12, 29, tzinfo=timezone.utc)
        a = job(oss="OSS-107346")
        b = job(oss="OSS-107347")
        c = job(oss="OSS-107348", done_date="")
        schedule = [("2027", stamp, "one", a), ("2027", stamp, "two", b),
                    ("2027", stamp, "three", c)]
        check = {"oss": "OSS-107346 OSS-107347", "steps": [{"name": "02 DUT 清单", "status": "ok"}],
                 "dut_counts": {"pass": 7, "fail": 1, "other": 0}}
        check2 = {"oss": "OSS-107348", "steps": [{"name": "02 DUT 清单", "status": "ok"}],
                  "dut_counts": {"pass": 303, "fail": 4, "other": 0}}
        cursor.fetchall.side_effect = [schedule, [("2027", stamp, "group1", check),
                                                  ("2027", stamp, "group2", check2)]]
        data = {"rows": [workload.make_row(fy, loc, value, date(2026, 12, 29))
                         for fy, _, loc, value in schedule]}
        with tempfile.TemporaryDirectory() as temp_dir:
            workload.attach_actuals(conn, data, date(2026, 12, 29), Path(temp_dir) / "missing.json")
        self.assertEqual([(r["actual"], r["actual_fail"]) for r in data["rows"]], [(8, 1), (8, 1), (307, 4)])
        self.assertTrue(data["rows"][0]["actual_shared"])
        self.assertTrue(data["rows"][0]["actual_attributable"])
        self.assertFalse(data["rows"][2]["actual_attributable"])

    def test_legacy_counts_require_matching_cache_and_keep_unknown_status(self):
        stamp = datetime(2026, 12, 29, tzinfo=timezone.utc)
        check = {"oss": "OSS-107145", "steps": [{"name": "02 DUT 清单", "status": "ok",
                 "text": "3 · 1 fail", "path": r"C:\site\02 DUT equipment list", "msg": "report.xlsx"}]}
        key = r"C:\site\02 DUT equipment list\report.xlsx|107145"
        cache = {key: {"fp": "v4:100:1000000000", "rows": [
            {"status": "Pass"}, {"status": "Fail"}, {"status": "Awaiting"}]}}
        self.assertEqual(workload.legacy_dut_counts(check, stamp, cache), {"pass": 1, "fail": 1, "other": 1})
        cache[key]["fp"] = "v4:100:9999999999999999999"
        self.assertIsNone(workload.legacy_dut_counts(check, stamp, cache))

    def test_shared_across_months_and_ambiguous_checks_are_not_allocated(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        stamp = datetime(2026, 12, 29, tzinfo=timezone.utc)
        a = job(oss="OSS-107346", done_date="2026-11-15")
        b = job(oss="OSS-107347", done_date="2026-12-15")
        schedule = [("2027", stamp, "one", a), ("2027", stamp, "two", b)]
        check = {"oss": "OSS-107346 OSS-107347", "steps": [{"name": "02 DUT 清单", "status": "ok"}],
                 "dut_counts": {"pass": 7, "fail": 1, "other": 0}}
        data = {"rows": [workload.make_row(fy, loc, value, date(2026, 12, 29))
                         for fy, _, loc, value in schedule]}
        cursor.fetchall.side_effect = [schedule, [("2027", stamp, "shared", check)]]
        with tempfile.TemporaryDirectory() as temp_dir:
            workload.attach_actuals(conn, data, date(2026, 12, 29), Path(temp_dir) / "missing.json")
        self.assertEqual([r["actual"] for r in data["rows"]], [8, 8])
        self.assertTrue(all(not r["actual_attributable"] for r in data["rows"]))

        cursor.fetchall.side_effect = [schedule, [("2027", stamp, "shared", check),
                                                  ("2027", stamp, "duplicate", check)]]
        data["rows"] = [workload.make_row(fy, loc, value, date(2026, 12, 29))
                        for fy, _, loc, value in schedule]
        with tempfile.TemporaryDirectory() as temp_dir:
            workload.attach_actuals(conn, data, date(2026, 12, 29), Path(temp_dir) / "missing.json")
        self.assertTrue(all(r["actual"] is None for r in data["rows"]))

        one_check = {**check, "oss": "OSS-107346"}
        cursor.fetchall.side_effect = [schedule, [("2027", stamp, "shared", check),
                                                  ("2027", stamp, "one-only", one_check)]]
        data["rows"] = [workload.make_row(fy, loc, value, date(2026, 12, 29))
                        for fy, _, loc, value in schedule]
        with tempfile.TemporaryDirectory() as temp_dir:
            workload.attach_actuals(conn, data, date(2026, 12, 29), Path(temp_dir) / "missing.json")
        self.assertTrue(all(r["actual"] is None for r in data["rows"]))

    def test_month_and_person_filters_and_download(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        today = date(2026, 12, 29)
        rows = [
            workload.make_row("2027", "one", job(), today),
            workload.make_row("2027", "two", job(who="Bob", done_date="2026-12-11",
                                                  boards={}, total_qty="8"), today),
            workload.make_row("2027", "three", job(who="Alice", done_date="2026-11-05",
                                                    boards={"A": 3}, total_qty="3"), today),
            workload.make_row("2027", "four", job(who="Bob", done_date=""), today),
            workload.make_row("2027", "five", job(who="Bob", done_date="2026-12-10"), today),
        ]
        rows[0].update(actual=5, actual_fail=1, actual_other=0, actual_group="g1", actual_shared=True,
                       actual_attributable=True)
        rows[2].update(actual=3, actual_fail=0, actual_other=0, actual_group="g3", actual_attributable=True)
        rows[3].update(actual=307, actual_fail=4, actual_other=0, actual_group="g4")
        rows[4].update(actual=5, actual_fail=1, actual_other=0, actual_group="g1", actual_shared=True,
                       actual_attributable=True)
        inlab = {"available": True, "first": "2026-12-01 10:00", "last": "2026-12-29 10:00", "rows": [
            inlab_job(), inlab_job(key="SO:456", dock="2026-11-10", current=True),
            inlab_job(key="SO:789", dock="", date_issue="缺 Dock 日期"),
        ]}
        data = {"available": True, "sources": {"2027": "2026-12-29 10:00"}, "rows": rows, "inlab": inlab}
        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir)
            runlog.write_logs(out, [], now=datetime(2026, 12, 29, 12),
                              log_dir=out, workload_data=data)
            with sync_playwright() as p:
                browser = p.chromium.launch(channel="msedge", headless=True)
                try:
                    page = browser.new_page()
                    page.goto((out / "logs.html").as_uri())
                    page.locator('[data-tab="work"]').click()
                    page.select_option("#work-person", "Bob")
                    self.assertEqual(page.locator("#work-cards b").all_text_contents(), ["3", "5", "18", "1", "1", "—"])
                    self.assertEqual(page.locator("#work-table tbody tr").count(), 3)
                    self.assertIn("共享清单", page.locator("#work-table").inner_text())
                    self.assertEqual(page.locator("#work-pending tbody tr").count(), 1)
                    self.assertIn("307 (4 fail)", page.locator("#work-pending").inner_text())
                    self.assertNotIn("型号明细", page.locator("#work-table").inner_text())
                    self.assertNotIn("型号合计", page.locator("#work-table").inner_text())
                    self.assertIn("完成状态未知", page.locator("#inlab-table").inner_text())
                    self.assertEqual(page.locator("#inlab-pending tbody tr").count(), 1)
                    page.select_option("#work-person", "Alice")
                    page.select_option("#work-month", "2026-11")
                    self.assertEqual(page.locator("#work-cards b").all_text_contents(), ["1", "3", "3", "0", "1", "—"])
                    self.assertIn("SO:456", page.locator("#inlab-table").inner_text())
                    self.assertTrue((out / "monthly-workload.xlsx").is_file())
                    page.locator("#lang").click()
                    self.assertIn("Monthly workload", page.locator('[data-tab="work"]').inner_text())
                    self.assertNotRegex(page.locator("#work-cards").inner_text(), r"[\u4e00-\u9fff]")
                    page.reload()
                    self.assertTrue(page.locator("#tab-work").is_visible())
                    empty_dir = out / "empty"
                    empty_dir.mkdir()
                    runlog.write_logs(empty_dir, [], now=datetime(2026, 12, 29, 12), log_dir=empty_dir)
                    page.goto((empty_dir / "logs.html").as_uri() + "#workload")
                    self.assertEqual(page.locator("#work-cards b").all_text_contents(), ["—"] * 6)
                    self.assertEqual(page.locator('a[href="monthly-workload.xlsx"]').count(), 0)
                finally:
                    browser.close()

    def test_locked_excel_does_not_hide_updated_workload_page(self):
        data = {"available": True, "sources": {"2027": "2026-12-29 10:00"}, "rows": []}
        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir)
            with patch.object(workload, "write_excel", side_effect=PermissionError("locked")):
                page = runlog.write_logs(out, [], now=datetime(2026, 12, 29, 12),
                                         log_dir=out, workload_data=data)
            html = page.read_text(encoding="utf-8")
            self.assertIn("Excel 导出暂不可用", html)
            self.assertNotIn("href='monthly-workload.xlsx'", html)


if __name__ == "__main__":
    unittest.main()
