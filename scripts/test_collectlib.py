import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402


class UnchangedRunTests(unittest.TestCase):
    def test_partial_run_is_not_skipped(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        for row, expected in ((("same", "completed"), True),
                              (("same", "completed_with_errors"), False),
                              (("same", "running"), False),
                              (("different", "completed"), False),
                              (None, False)):
            with self.subTest(row=row):
                cursor.fetchone.return_value = row
                self.assertEqual(L.unchanged_since_last_run(conn, "standards_list", "same"), expected)


if __name__ == "__main__":
    unittest.main()
