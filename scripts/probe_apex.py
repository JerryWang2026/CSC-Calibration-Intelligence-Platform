"""Read-only APEX probe: logs in, opens a page and dumps its structure (no writes to the site).

Usage: python scripts/probe_apex.py <url> <out_dir> [--show-browser]
Credentials come from APEX_USER / APEX_PASS (environment or the ignored .env).
"""
import argparse
import json
import os
import sys
from pathlib import Path

LOGIN_URL = "https://apex.natinst.com/apexp/f?p=NIAPEXMENU:101"


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("out_dir")
    ap.add_argument("--show-browser", action="store_true")
    ap.add_argument("--csv", action="store_true", help="also fetch the page's CSV export")
    args = ap.parse_args()

    load_env(Path(__file__).resolve().parent.parent / ".env")
    user, pwd = os.environ.get("APEX_USER"), os.environ.get("APEX_PASS")
    if not user or not pwd:
        print("APEX_USER / APEX_PASS not set", file=sys.stderr)
        return 2

    from playwright.sync_api import sync_playwright

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.show_browser, channel="msedge")
        context = browser.new_context()
        context.set_default_timeout(90000)
        page = context.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        page.get_by_placeholder("username").fill(user)
        page.get_by_placeholder("password").fill(pwd)
        page.get_by_role("button", name="Login").click()
        page.wait_for_load_state("networkidle")
        if page.locator("#P101_PASSWORD").count() > 0:
            raise RuntimeError("Login failed (login form still shown)")

        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle")
        page.screenshot(path=str(out / "page.png"), full_page=True)
        info = {
            "url": page.url,
            "title": page.title(),
            "inputs": page.eval_on_selector_all(
                "input,select,textarea,button",
                "els => els.map(e => ({tag:e.tagName, name:e.name, id:e.id, type:e.type, text:(e.innerText||e.value||'').slice(0,60)}))",
            ),
            "table_headers": page.eval_on_selector_all(
                "table",
                "ts => ts.map(t => Array.from(t.querySelectorAll('th')).map(h => h.innerText.trim()))",
            ),
            "links_csv": page.eval_on_selector_all(
                "a", "as => as.filter(a => /csv|download|export/i.test(a.innerText+a.href)).map(a => ({t:a.innerText.trim(), h:a.href}))"
            ),
        }
        (out / "structure.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        (out / "page.html").write_text(page.content(), encoding="utf-8")
        if args.csv:
            ids = {n: page.locator(f"input[name='{n}']").first.get_attribute("value") for n in ("p_flow_id", "p_flow_step_id", "p_instance")}
            text = page.evaluate(
                """async ({f, s, i}) => (await fetch(`/apexp/wwv_flow.show?p_flow_id=${f}&p_flow_step_id=${s}&p_instance=${i}&p_request=CSV`, {credentials: 'include'})).text()""",
                {"f": ids["p_flow_id"], "s": ids["p_flow_step_id"], "i": ids["p_instance"]},
            )
            (out / "export.csv").write_text(text, encoding="utf-8")
            print(f"[OK] csv chars={len(text)} head={text[:80]!r}")
        print(f"[OK] wrote {out}")
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
