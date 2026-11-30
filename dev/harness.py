#!/usr/bin/env python3
"""Headless, fully-autonomous round-trip test for puppet (the dev loop from PUPPET.md).

Spins a real (headless Firefox) browser via Playwright, injects the userscript core
with add_init_script (the same hook GM provides), points it at local fixtures, and
drives the real `puppet` client against it — asserting the full RPC round-trips.

Run:  python dev/harness.py      (requires: pip install playwright && playwright install firefox)
"""

from __future__ import annotations

import functools
import http.server
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def run() -> bool:
    tmp = tempfile.mkdtemp(prefix="puppet-dev-")
    os.environ["PUPPET_HOME"] = tmp

    from puppetd import client, config
    from puppetd import daemon as daemon_mod
    from puppetd.store import Store

    cfg = config.ensure()
    cfg["host"], cfg["port"] = "127.0.0.1", free_port()
    cfg["match"] = ["*://127.0.0.1:*/*"]   # control is opt-in; opt the fixture origin in
    config.save(cfg)
    # One feed rule: only the SPA's /page2 route, so the check below also proves
    # the rule is re-resolved on a pushState route change.
    _, rules_path = config.feed_paths(cfg)
    rules_path.write_text(json.dumps({
        "settleMs": 300, "maxSettleMs": 2000, "pollMs": 200, "notify": "none",
        "sites": [{"name": "fixture", "hostSuffix": "127.0.0.1", "pathPrefix": "/page2",
                   "terms": ["page2"], "auto": True, "minChars": 0}],
    }))

    store = Store(config.root())
    threading.Thread(
        target=daemon_mod.serve,
        args=(cfg["host"], cfg["port"], store, cfg["secret"]),
        daemon=True,
    ).start()

    # Serve fixtures over http so the page has a real origin (file:// blocks fetch).
    fixtures = ROOT / "dev" / "fixtures"
    fport = free_port()
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(fixtures))
    fsrv = http.server.ThreadingHTTPServer(("127.0.0.1", fport), handler)
    threading.Thread(target=fsrv.serve_forever, daemon=True).start()
    fixture_url = f"http://127.0.0.1:{fport}/spa.html"

    time.sleep(0.3)

    results: list[tuple[str, bool]] = []

    def check(name, cond, extra=""):
        ok = bool(cond)
        results.append((name, ok))
        print(("PASS" if ok else "FAIL"), "-", name, ("  " + str(extra)) if extra and not ok else "")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP - playwright not installed (pip install playwright && playwright install firefox)")
        return True

    core = (ROOT / "userscript" / "core.js").read_text()
    cfg_js = json.dumps({
        "daemon": f"http://127.0.0.1:{cfg['port']}",
        "secret": cfg["secret"],
        "pollTimeout": 25,
    })

    with sync_playwright() as p:
        browser = p.firefox.launch(headless=True)
        page = browser.new_page()
        page.add_init_script(f"window.__PUPPET_CFG = {cfg_js};")
        page.add_init_script(core)
        page.goto(fixture_url)
        time.sleep(1.2)  # let the userscript capture + start polling

        st = client.status()
        check("status reports a connected tab", st and st.get("connected") is True, st)

        r = client.js("return location.href")
        check("js returns a synchronous read", r.get("ok") and "spa.html" in str(r.get("value")), r)

        last = client.history_last()
        check("initial capture landed in history", last and "spa.html" in (last.get("url") or ""), last)

        client.js("document.getElementById('nav').click(); return true;")
        time.sleep(1.2)
        last2 = client.history_last()
        check("history tracks a pushState route change", last2 and "/page2" in (last2.get("url") or ""), last2)

        time.sleep(1.0)  # settle (300ms) + save
        fed = client.feed_recent()
        check("feed captured the matching route, and only it",
              len(fed) == 1 and fed[0]["url"].endswith("/page2") and fed[0]["site"] == "fixture", fed)

        client.js("document.getElementById('load').click(); return true;")
        r2 = client.js("return await waitFor('#async-result').then(function(e){return e.textContent;})")
        check("waitFor resolves async content", r2.get("ok") and r2.get("value") == "loaded", r2)

        # Full navigations replace the script instance; the session (and pin) must follow.
        client.pin(client.status()["active_tab"])
        before = client.status()["active_tab"]
        nav = client.navigate(f"http://127.0.0.1:{fport}/other.html", timeout=15)
        check("navigate re-attaches on the new page",
              nav.get("ok") and nav.get("tab") != before and nav["url"].endswith("/other.html"), nav)
        st = client.status()
        check("pin followed the navigation", st.get("pinned") == nav.get("tab"), st)
        r4 = client.js("return location.pathname")
        check("next command reaches the new page", r4.get("value") == "/other.html", r4)

        # A click that navigates (no navigate() call) must hand off too.
        client.js("setTimeout(() => document.getElementById('back').click(), 50); return 1")
        time.sleep(2.0)
        r5 = client.js("return location.pathname")
        check("click-driven navigation keeps the session", r5.get("value") == "/spa.html", r5)

        # Fail-closed scope: a page whose baked-in allowlist doesn't cover it sends nothing at all,
        # whatever @match let it run on (a stale install).
        seen = []
        off = browser.new_page()
        off.on("request", lambda r: seen.append(r.url) if f":{cfg['port']}/" in r.url else None)
        off.add_init_script("window.__PUPPET_CFG = %s;" % json.dumps({
            "daemon": f"http://127.0.0.1:{cfg['port']}", "secret": cfg["secret"],
            "allow": {"globs": ["*://*.carfax.com/*"],
                      "feeds": [{"host": "127.0.0.1", "path": "/marketplace"}]}}))
        off.add_init_script(core)
        off.goto(fixture_url)
        time.sleep(2.0)
        check("an off-allowlist page makes no daemon requests", seen == [], seen)

        browser.close()

    # With no tab alive, js must time out with a clear error (never hang).
    r3 = client.js("return 1", timeout=3)
    check("js times out cleanly when no tab responds",
          (not r3.get("ok")) and "tab" in str(r3.get("error", "")).lower(), r3)

    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    return all(ok for _, ok in results)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
