import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import i18n  # noqa: E402

CASES = {
    "1C18320：网站上的校准日期是 2025-08-28，证书是 2026-12-01，新证书还没上传":
        "1C18320: website shows cal date 2025-08-28, certificate is 2026-12-01 – new certificate not uploaded yet",
    "CK-001.docx：用的是 Rev 7.0，任务开始时（2026-08-25）应使用 Rev 8.0（2026-06-22 生效）":
        "CK-001.docx: uses Rev 7.0, but Rev 8.0 (effective 2026-06-22) applied when the job started (2026-08-25)",
    "手动（按时间推断） · 1分01秒 · 问题 新增 0 / 解决 0 / 未解决 7":
        "Manual (inferred from time) · 1m 01s · issues: 0 new / 0 resolved / 7 open",
    "未解决 3 个（1 个任务）": "3 open (1 jobs)",
    "2026-12-01 星期二": "2026-12-01 Tue",
}


class TranslateTests(unittest.TestCase):
    def test_stored_check_messages_and_run_log_text(self):
        for zh, en in CASES.items():
            self.assertEqual(i18n.translate(zh), en)

    def test_long_sentences_win_over_number_patterns(self):
        out = i18n.translate("结束 5 天后仍缺的才提醒，之前算准备中；fail 的板卡不出证书，不算缺。")
        self.assertNotRegex(out, r"[\u4e00-\u9fff]")
        self.assertIn("5 days after the job ends", out)

    def test_html_keeps_tags_and_translates_text(self):
        self.assertEqual(i18n.translate_html("<p class='x' title='复制路径'>运行日志</p>"),
                         "<p class='x' title='Copy path'>Run log</p>")

    def test_browser_translation_matches_python(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required")
        js = i18n.script().split("<script>", 1)[1].rsplit("</script>", 1)[0]
        harness = """
const store={};global.localStorage={getItem:k=>store[k]??null,setItem:(k,v)=>{store[k]=v}};
localStorage.setItem('csc-lang','en');
global.document={readyState:'loading',addEventListener(){},title:'',documentElement:{},querySelectorAll:()=>[]};
global.window=global;global.MutationObserver=class{observe(){}};
eval(require('fs').readFileSync(0,'utf8'));
console.log(JSON.stringify(%s.map(s=>T(s))));
""" % json.dumps(list(CASES), ensure_ascii=False)
        r = subprocess.run([node, "-e", harness], input=js, text=True, encoding="utf-8", capture_output=True, check=True)
        self.assertEqual(json.loads(r.stdout), list(CASES.values()))


if __name__ == "__main__":
    unittest.main()
