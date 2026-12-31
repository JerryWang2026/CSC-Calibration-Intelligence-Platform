import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect_safety as safety


class SafetyTests(unittest.TestCase):
    def test_sso_button_is_selected_automatically(self):
        page = MagicMock()
        page.url = "https://emerson.my.cority.com/#/login"
        tab, sso = MagicMock(), MagicMock()
        tab.count.side_effect = [0, 1]
        sso.count.return_value = 1
        sso.is_visible.return_value = True
        page.get_by_role.side_effect = lambda role, **kwargs: tab if role == "tab" else sso
        safety.wait_for_tasks(page, interactive=False)
        sso.click.assert_called_once_with(timeout=10000)

    def test_sso_email_prompt_requires_manual_login(self):
        page = MagicMock()
        page.url = "https://emerson.okta.com/login"
        tab, email = MagicMock(), MagicMock()
        tab.count.return_value = 0
        email.count.return_value = 1
        email.is_visible.return_value = True
        page.get_by_role.side_effect = lambda role, **kwargs: tab if role == "tab" else email
        with self.assertRaisesRegex(ValueError, "requires manual sign-in"):
            safety.wait_for_tasks(page, interactive=False)
        email.fill.assert_not_called()

    def test_does_not_click_sso_on_unexpected_host(self):
        page = MagicMock()
        page.url = "https://unexpected.example/login"
        tab = MagicMock()
        tab.count.return_value = 0
        page.get_by_role.return_value = tab
        with patch.object(safety.time, "monotonic", side_effect=[0, 0, 46]):
            with self.assertRaises(ValueError):
                safety.wait_for_tasks(page, interactive=False)
        self.assertTrue(all(call.args[0] == "tab" for call in page.get_by_role.call_args_list))

    def test_pagination_range_validation(self):
        self.assertEqual(safety.parse_range(" 1 – 20 of 1,234 "), (1, 20, 1234))
        self.assertEqual(safety.parse_range("0 of 0"), (0, 0, 0))
        for invalid in ("", "1 – 20 of 10", "0 – 0 of 0", "Login required"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                safety.parse_range(invalid)

    def test_bad_snapshot_is_not_treated_as_zero(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "tasks.json"
            path.write_text(json.dumps({"snapshot": {"at": "2026-12-29", "incomplete": []}}))
            with self.assertRaises(ValueError):
                safety.load_state(path)

    def test_failure_retains_last_success_and_records_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "tasks.json"
            snapshot = {"at": "2026-12-29T10:00:00+08:00", "incomplete": [["Task"]], "complete": []}
            safety.save_state({"snapshot": snapshot, "last_attempt": {"ok": True}}, path)
            load, save = safety.load_state, safety.save_state
            with patch.object(safety, "load_state", side_effect=lambda: load(path)), \
                 patch.object(safety, "save_state", side_effect=lambda state: save(state, path)), \
                 patch.object(safety, "collect", side_effect=ValueError("Login required")), \
                 patch.object(sys, "argv", ["collect_safety.py"]):
                self.assertEqual(safety.main(), 1)
            saved = load(path)
            self.assertEqual(saved["snapshot"], snapshot)
            self.assertFalse(saved["last_attempt"]["ok"])
            self.assertEqual(saved["last_attempt"]["error"], "Login required")

    def test_collects_all_pages_without_counting_first_page_only(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        html = """
        <button role="tab" onclick="show(0)">Incomplete</button>
        <button role="tab" onclick="show(1)">Complete</button>
        <section id="panel" role="tabpanel" aria-label="Incomplete"></section>
        <script>
        function show(n) {
          const panel = document.querySelector('#panel');
          panel.setAttribute('aria-label', n === 2 ? 'Complete' : 'Incomplete');
          panel.innerHTML = n === 2
            ? '<ul></ul><div class="mat-mdc-paginator-range-label">0 of 0</div>'
            : '<ul><li><button>' + (n ? 'Second task' : 'First task') + '</button></li></ul>' +
              '<div class="mat-mdc-paginator-range-label">' + (n ? '2 – 2 of 2' : '1 – 1 of 2') + '</div>' +
              '<button aria-label="Next Page" onclick="show(1)" ' + (n ? 'disabled' : '') + '>Next</button>';
        }
        document.querySelectorAll('[role=tab]')[1].onclick = () => show(2);
        show(0);
        </script>
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            try:
                page = browser.new_page()
                page.set_content(html)
                self.assertEqual(safety.read_tab(page, "Incomplete"), [["First task"], ["Second task"]])
                self.assertEqual(safety.read_tab(page, "Complete"), [])
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
