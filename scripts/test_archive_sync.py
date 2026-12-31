import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive_sync as A  # noqa: E402


def docx(path: Path, body: str, sp_meta: str | None = None, mtime: float = 1_700_000_000):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", body)
        if sp_meta is not None:  # what SharePoint adds on upload
            z.writestr("docProps/custom.xml", sp_meta)
            z.writestr("[trash]/0000.dat", "x")
    os.utime(path, (mtime, mtime))


class ArchiveSyncTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.src, self.dst = Path(t.name) / "server", Path(t.name) / "sp"
        self.audit = Path(t.name) / "audit.log"

    def test_sharepoint_metadata_is_not_a_change(self):
        docx(self.src / "01 Shipped equipment/CK-001.docx", "rev 8")
        docx(self.dst / "01 Shipped equipment/CK-001.docx", "rev 8", sp_meta="<sp/>", mtime=1_600_000_000)
        self.assertEqual(A.plan(self.src, self.dst)["copy"], [])

    def test_new_and_changed_files_are_copied_extra_files_kept(self):
        docx(self.src / "01 Shipped equipment/CK-001.docx", "rev 8", mtime=1_700_000_000)
        docx(self.dst / "01 Shipped equipment/CK-001.docx", "rev 7", sp_meta="<sp/>", mtime=1_600_000_000)
        (self.src / "06 cal data").mkdir()
        (self.src / "06 cal data/a.csv").write_text("1")
        (self.src / "~$CK-001.docx").write_text("lock")
        (self.dst / "note.txt").write_text("only on SharePoint")
        with patch.object(A, "AUDIT", self.audit):
            res = A.sync(self.src, self.dst, "OSS-1")
        self.assertEqual(sorted(res["done"]), [("01 Shipped equipment\\CK-001.docx" if os.sep == "\\" else
                                                 "01 Shipped equipment/CK-001.docx", "changed"),
                                                (str(Path("06 cal data/a.csv")), "new")])
        self.assertEqual(res["extra"], ["note.txt"])
        self.assertTrue((self.dst / "note.txt").exists())  # never deleted
        self.assertFalse((self.dst / "~$CK-001.docx").exists())
        self.assertEqual(A.plan(self.src, self.dst)["copy"], [])  # second run: nothing left to copy
        log = self.audit.read_text(encoding="utf-8")
        self.assertIn("overwrite", log)
        self.assertIn("OSS-1", log)

    def test_dry_run_copies_nothing(self):
        (self.src).mkdir()
        (self.src / "a.pdf").write_text("x")
        res = A.sync(self.src, self.dst, "OSS-1", dry=True)
        self.assertEqual(res["copy"], [("a.pdf", "new")])
        self.assertFalse(self.dst.exists())

    def test_archive_year_comes_from_the_folder_name(self):
        roots = {"2026": Path("R2026")}
        self.assertEqual(A.target_for(Path("202612+SAE Dongguan OSS-107346"), roots), Path("R2026/202612+SAE Dongguan OSS-107346"))
        self.assertIsNone(A.target_for(Path("202701+X OSS-1"), roots))


if __name__ == "__main__":
    unittest.main()
