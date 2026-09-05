"""Browserless smoke tests for the daemon/store/client wiring.

These need no Playwright — they simulate the userscript with a plain thread that
polls the daemon and answers commands. The full real-browser round-trip lives in
dev/harness.py. Run: python tests/test_smoke.py  (or: pytest tests/).
"""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _start():
    os.environ["PUPPET_HOME"] = tempfile.mkdtemp(prefix="puppet-test-")
    from puppetd import config
    from puppetd import daemon as daemon_mod
    from puppetd.store import Store

    cfg = config.ensure()
    cfg["host"], cfg["port"] = "127.0.0.1", _free_port()
    config.save(cfg)
    store = Store(config.root())
    threading.Thread(
        target=daemon_mod.serve,
        args=(cfg["host"], cfg["port"], store, cfg["secret"]),
        daemon=True,
    ).start()
    time.sleep(0.2)
    return store


def _fake_browser(store, answers, stop):
    """Stand in for the userscript: poll for commands, answer, post results."""
    while not stop.is_set():
        cmd = store.poll(0.5, "testtab", True, "http://example.test/")
        if not cmd:
            continue
        store.put_result(cmd["id"], {"ok": True, "value": answers.get(cmd["code"], cmd["code"])})


def test_js_roundtrip():
    store = _start()
    from puppetd import client

    stop = threading.Event()
    answers = {"return location.href": "http://example.test/"}
    threading.Thread(target=_fake_browser, args=(store, answers, stop), daemon=True).start()

    r = client.js("return location.href")
    assert r["ok"] and r["value"] == "http://example.test/", r
    stop.set()


def test_capture_history():
    store = _start()
    from puppetd import client

    store.add_capture("http://example.test/page2", "2026-01-01T00:00:00Z", "example.test",
                      "<html><body>hi</body></html>", "Page 2")
    last = client.history_last()
    assert last["url"] == "http://example.test/page2", last
    assert Path(last["file"]).exists(), last
    assert client.status()["captures"] == 1


def test_js_timeout_when_no_tab():
    _start()
    from puppetd import client

    r = client.js("return 1", timeout=1)
    assert not r["ok"] and "tab" in r["error"].lower(), r


def test_status_disconnected_initially():
    _start()
    from puppetd import client

    assert client.status()["connected"] is False


def _main():
    failures = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS -", name)
            except AssertionError as e:
                failures += 1
                print("FAIL -", name, e)
    print(f"\n{'ALL PASS' if not failures else str(failures) + ' FAILED'}")
    return failures


if __name__ == "__main__":
    sys.exit(1 if _main() else 0)
