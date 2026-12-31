import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import onsite_mail as M  # noqa: E402

JOB = {"oss": "OSS-106611", "customer": "Infineon Wuxi", "who": "Wantao/Qing", "start": "2025-10-12", "end": "2025-10-22",
       "path": r"\\server\share\OSS-106611",
       "steps": [{"name": "OSS 编号", "status": "ok", "text": "已填", "msg": "", "items": []},
                 {"name": "NI 网站", "status": "fail", "text": "100/101", "msg": "1 张证书在 NI 网站上没有对上",
                  "path": "https://sine.ni.com/apps/utf8/nical.main",
                  "items": [{"sn": "MP3.23.22.1037", "model": "", "why": "网站查不到这个 SN"}]}]}


class OnsiteMailTests(unittest.TestCase):
    def test_recipients_split_owners_and_flag_unknown(self):
        to, unknown = M.recipients("Wantao/Qing、Bob")
        self.assertEqual([e for _, e in to], ["chang.wantao@emerson.com", "qing.xiong@emerson.com"])
        self.assertEqual(unknown, ["Bob"])

    def test_body_lists_failing_items_only(self):
        body = M.body_html(JOB, "OSS-106611.png")
        self.assertIn("MP3.23.22.1037", body)
        self.assertIn("网站查不到这个 SN", body)
        self.assertIn("cid:OSS-106611.png", body)
        self.assertNotIn("OSS 编号", body)

    def test_digest_changes_when_problems_change(self):
        changed = {**JOB, "steps": [JOB["steps"][0], {**JOB["steps"][1], "items": []}]}
        self.assertNotEqual(M.digest(JOB), M.digest(changed))

    def test_latest_prefers_sent_over_newer_draft(self):
        log = [{"oss": "106611", "created": "2026-12-16T10:00:00", "sent": "2026-12-16T10:01:00"},
               {"oss": "106611", "created": "2026-12-16T11:00:00", "sent": None}]
        self.assertEqual(M.latest_by_job(log)["106611"]["sent"], "2026-12-16T10:01:00")


if __name__ == "__main__":
    unittest.main()
