import unittest
from datetime import date

from scripts.collect_certs import parse_calibration_date, parse_certificate_filename


class CertificateParsingTests(unittest.TestCase):
    def test_existing_filename_date_pattern(self):
        parsed = parse_certificate_filename("100105_20241205.pdf", "folder-id")
        self.assertEqual(parsed, ("100105", None, date(2024, 12, 5), "filename", None))

    def test_infineon_filename_extracts_sn_and_uses_folder_id(self):
        parsed = parse_certificate_filename(
            "MP3.21.33.1007 - S25259048A_Certificate.pdf",
            "asset-1007",
        )
        self.assertEqual(parsed, ("asset-1007", "MP3.21.33.1007", None, None, None))

    def test_calibration_date_is_read_from_labeled_pdf_text(self):
        self.assertEqual(
            parse_calibration_date("Date of calibration:\n10.12.2026"),
            date(2026, 12, 10),
        )

    def test_different_labeled_calibration_dates_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "multiple different"):
            parse_calibration_date(
                "Calibration Date: 2026-12-10\nCalibration Date: 2026-12-11"
            )


if __name__ == "__main__":
    unittest.main()
