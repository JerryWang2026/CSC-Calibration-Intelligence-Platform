"""Dev helper: list Chinese text left on the dashboard and log page in English mode (python scripts/i18n_harvest.py)."""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collectlib as L  # noqa: E402

CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
REPORTS = L.ROOT / ".local" / "reports"
JS = """() => { const out = [];
  const w = document.createTreeWalker(document.body, 5);
  let n; while ((n = w.nextNode())) {
    if (n.nodeType === 3) { if (!n.parentElement.closest('script,style,[data-noi18n]')) out.push(n.nodeValue.trim()); }
    else for (const a of ['title', 'placeholder', 'aria-label']) if (n.hasAttribute(a) && !n.closest('[data-noi18n]')) out.push(n.getAttribute(a)); }
  out.push(document.title); return out; }"""


def main() -> int:
    from playwright.sync_api import sync_playwright
    left, scripts = {}, set()
    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="msedge", headless=True)
        page = b.new_page()
        page.add_init_script("localStorage.setItem('csc-lang','en')")
        page.route("**/refresh-status.html*", lambda r: r.abort())
        for name in ("dashboard.html", "logs.html"):
            page.goto((REPORTS / name).as_uri())
            texts = page.evaluate(JS)
            if name == "dashboard.html":
                for q in ("pxi", "34", "fluke"):
                    page.fill("#dq", q)
                    page.wait_for_timeout(200)
                    texts += page.evaluate(JS)
            else:
                page.click("button[data-tab=iss]")
                for v in page.eval_on_selector_all("#mon option", "os => os.map(o => o.value)"):
                    page.select_option("#mon", v)
                    texts += page.evaluate(JS)
            for t in texts:
                if t and CJK.search(t):
                    left.setdefault(t, name)
            html = (REPORTS / name).read_text(encoding="utf-8")
            for s in re.findall(r"<script>(.*?)</script>", html, re.S):
                if "const I=" in s:
                    continue
                scripts.update(m for m in re.findall(r"'([^'\n]*)'|`([^`\n]*)`", s) for m in m if m and CJK.search(m))
        b.close()
    out = {"text": sorted(left), "script": sorted(scripts)}
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if target:
        target.write_text(json.dumps(out, ensure_ascii=False, indent=0), encoding="utf-8")
    else:
        print(json.dumps(out, ensure_ascii=False, indent=0))
    print(f"{len(left)} text, {len(scripts)} script strings left", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
