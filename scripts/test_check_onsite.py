import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_onsite as C  # noqa: E402


class CertSnDatesTests(unittest.TestCase):
    def test_mp300_certificates_use_dut_cal_date(self):
        names = ["MP3.22.45.1008 - S24821956A_Certificate.pdf",
                 "MP3.23.21.1014 - S24821006A_Certificate.pdf",
                 "9072435F-5739.doc"]
        got = C.cert_sn_dates(names, {"MP3.22.45.1008": date(2025, 10, 9)})
        self.assertEqual(got, {"MP3.22.45.1008": date(2025, 10, 9), "MP3.23.21.1014": C.NO_DATE})

    def test_dut_cal_date_formats(self):
        self.assertEqual(C.parse_day("2025-10-09 00:00:00"), "2025-10-09")
        self.assertEqual(C.parse_day("09-Oct-25"), "2025-10-09")
        self.assertEqual(C.parse_day("Passed"), "")


class NiCertificateMatchTests(unittest.TestCase):
    def test_missing_certificate_date_matches_only_existing_site_record(self):
        self.assertTrue(C.NiSite.matches({"date": "2025-10-09"}, C.NO_DATE))
        self.assertFalse(C.NiSite.matches({"date": None}, C.NO_DATE))

    def test_certificate_date_still_allows_one_day_tolerance(self):
        cert = date(2025, 10, 9)
        self.assertTrue(C.NiSite.matches({"date": "2025-10-08"}, cert))
        self.assertFalse(C.NiSite.matches({"date": "2025-10-07"}, cert))

    def test_missing_date_check_does_not_claim_date_was_verified(self):
        sn = "MP3.23.21.1014"
        ni = SimpleNamespace(enabled=True, error="", cache={sn: {"date": "2025-10-09"}}, lookup=Mock())
        result = C.ni_step([f"{sn} - S24821006A_Certificate.pdf"], ni, "warn", [])
        self.assertEqual(result["status"], "ok")
        self.assertIn("仅核对 SN", result["msg"])
        self.assertIn("缺 Cal Date", result["msg"])

    def test_missing_date_and_missing_site_record_are_reported(self):
        sn = "MP3.23.21.1014"
        ni = SimpleNamespace(enabled=True, error="", cache={sn: {"date": None}}, lookup=Mock())
        result = C.ni_step([f"{sn} - S24821006A_Certificate.pdf"], ni, "warn", [])
        self.assertEqual(result["status"], "warn")
        self.assertIn("DUT 清单没有 Cal Date", result["items"][0]["why"])


class FormRevisionTests(unittest.TestCase):
    HISTORY = [(date(2025, 3, 13), "7.0"), (date(2026, 4, 20), "8.0"), (date(2026, 7, 17), "9.0")]

    def form(self, rev):
        import tempfile
        import openpyxl
        d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, d)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Revision History"
        ws.append(["Document Revision History"])
        ws.append(["Date", "Revision", "Description of Changes"])
        for day, r in self.HISTORY:
            if rev is not None and C.rev_key(r) <= C.rev_key(rev):
                ws.append([datetime(day.year, day.month, day.day), int(float(r)), "x"])
        f = d / "Customer_Field Calibration Daily Report.xlsm"
        wb.save(f)
        return f

    def check(self, rev, start):
        return C.form_step("FM-002", [self.form(rev)], self.HISTORY, start, {}, "warn", Path("."))

    def test_docx_style_rows_keep_table_order(self):
        rows = [["Date", "Revision", "Description of Changes"], ["10/16/2024", "6.0", "logo"], ["05/06/2025", "7.0", "s1"]]
        self.assertEqual(C.history_rows(rows), [(date(2024, 10, 16), "6.0"), (date(2025, 5, 6), "7.0")])

    def test_old_revision_is_fine_before_the_new_one_took_effect(self):
        r = self.check("8.0", date(2026, 7, 1))
        self.assertEqual((r["status"], r["text"]), ("ok", "Rev 8.0"))
        self.assertIn("任务开始后才更新", r["msg"])

    def test_old_revision_after_the_new_one_took_effect_is_flagged(self):
        r = self.check("8.0", date(2026, 10, 9))
        self.assertEqual(r["status"], "warn")
        self.assertIn("应使用 Rev 9.0（2026-07-17 生效）", r["msg"])

    def test_missing_revision_table_is_flagged(self):
        self.assertEqual(self.check(None, date(2026, 10, 9))["status"], "warn")

    def test_missing_failure_report_is_not_a_problem(self):
        r = C.form_step("FM-003", [], self.HISTORY, date(2026, 10, 9), {}, "warn", Path("."))
        self.assertEqual(r["status"], "ok")


if __name__ == "__main__":
    unittest.main()
