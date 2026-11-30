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


def _http(method, path, body=None, secret=None, url=None):
    """Raw request to the test daemon -> (status, parsed body or text)."""
    import json
    import urllib.error
    import urllib.request
    from puppetd import config

    cfg = config.load()
    req = urllib.request.Request(f"http://127.0.0.1:{cfg['port']}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    if secret:
        req.add_header("X-Puppet-Secret", secret)
    if url:
        req.add_header("X-Puppet-Url", url)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, raw.decode()


def _set_rules(rules):
    import json
    from puppetd import config

    _, rules_path = config.feed_paths(config.load())
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    rules_path.write_text(json.dumps(rules))


FB_RULES = {"minRecaptureSec": 900, "sites": [
    {"name": "fb", "hostSuffix": "facebook.com", "pathPrefix": "/marketplace/",
     "terms": ["porsche"], "auto": True, "minChars": 0}]}


def test_every_route_needs_the_secret():
    _start()
    for method, path in [("GET", "/status"), ("GET", "/config"), ("GET", "/poll"),
                         ("GET", "/feed/index"), ("POST", "/feed"), ("POST", "/js"),
                         ("GET", "/tether.user.js"), ("GET", "/")]:
        st, _ = _http(method, path, {} if method == "POST" else None, secret="wrong")
        assert st == 401, (method, path, st)


def test_install_is_gated_and_covers_feed_hosts():
    _start()
    from urllib.parse import quote

    from puppetd import config

    _set_rules(FB_RULES)
    secret = config.load()["secret"]
    st, _ = _http("GET", "/tether.user.js")
    assert st == 401, st
    st, js = _http("GET", f"/tether.user.js?k={quote(secret)}")
    assert st == 200 and secret in js, st
    assert "// @match        *://*.facebook.com/*" in js, js[:800]
    assert f"@updateURL    http://127.0.0.1:{config.load()['port']}/tether.user.js?k=" in js


def test_feed_save_dedupe_and_recapture():
    _start()
    from puppetd import client, config

    _set_rules(FB_RULES)
    secret = config.load()["secret"]
    page = {"url": "https://www.facebook.com/marketplace/item/1", "title": "t",
            "matched": ["porsche"], "trigger": "auto", "textHash": "h1",
            "html": "<html><body>porsche</body></html>"}

    st, r = _http("POST", "/feed", page, secret)
    assert st == 200 and r["status"] == "saved", r
    feed_dir, _ = config.feed_paths(config.load())
    assert (feed_dir / r["file"]).exists(), r
    assert _http("POST", "/feed", page, secret)[1]["status"] == "duplicate"
    assert _http("POST", "/feed", {**page, "textHash": "h2"}, secret)[1]["status"] == "too-soon"
    assert _http("POST", "/feed", {**page, "trigger": "manual"}, secret)[1]["status"] == "saved"
    other = {**page, "url": "https://example.com/"}
    assert _http("POST", "/feed", other, secret)[1]["status"] == "no-rule"
    assert len(client.feed_recent()) == 2
    assert client.status()["feed"]["captures"] == 2


def test_control_only_on_match_globs():
    store = _start()
    from puppetd import config

    cfg = config.load()
    cfg["match"] = ["*://*.carfax.com/*"]
    config.save(cfg)
    _set_rules(FB_RULES)
    secret = cfg["secret"]

    st, c = _http("GET", "/config", secret=secret, url="https://www.facebook.com/marketplace/x")
    assert st == 200 and c["control"] is False and c["feed"]["site"]["name"] == "fb", c
    st, c = _http("GET", "/config", secret=secret, url="https://www.carfax.com/vdp")
    assert c["control"] is True and c["feed"]["site"] is None, c
    st, _ = _http("GET", "/poll", secret=secret, url="https://www.facebook.com/marketplace/x")
    assert st == 403, st
    st, _ = _http("POST", "/capture", {"url": "https://www.facebook.com/", "html": "x"},
                  secret=secret, url="https://www.facebook.com/")
    assert st == 403 and store.history_last() is None, st


def test_page_and_stable_version():
    _start()
    from urllib.parse import quote

    from puppetd import config

    secret = config.load()["secret"]
    assert _http("GET", "/")[0] == 401
    st, page = _http("GET", f"/?k={quote(secret)}")
    assert st == 200 and "Install / update" in page and "/*BOOT*/null" not in page, st

    ver = lambda js: next(l for l in js.splitlines() if l.startswith("// @version")).split()[-1]
    v1 = ver(_http("GET", f"/tether.user.js?k={quote(secret)}")[1])
    v2 = ver(_http("GET", f"/tether.user.js?k={quote(secret)}")[1])
    assert v1 == v2, (v1, v2)
    st, status = _http("GET", "/status", secret=secret)
    assert status["script"]["version"] == v1, status["script"]

    _set_rules(FB_RULES)  # a new feed domain changes @match -> new version
    import time
    time.sleep(1.1)
    v3 = ver(_http("GET", f"/tether.user.js?k={quote(secret)}")[1])
    assert v3 != v1, (v1, v3)


def test_clients_report_their_version():
    _start()
    import json
    import urllib.request

    from puppetd import client, config

    _set_rules(FB_RULES)
    cfg = config.load()
    req = urllib.request.Request(f"http://127.0.0.1:{cfg['port']}/config")
    for k, v in {"X-Puppet-Secret": cfg["secret"], "X-Puppet-Tab": "t1", "X-Puppet-Ver": "0.2.1",
                 "X-Puppet-Url": "https://www.facebook.com/marketplace/"}.items():
        req.add_header(k, v)
    json.loads(urllib.request.urlopen(req, timeout=5).read())
    cl = client.status()["clients"]
    assert cl and cl[0]["tab"] == "t1" and cl[0]["ver"] == "0.2.1" and cl[0]["control"] is True, cl
    # A feed-only tab must not become the routing target.
    assert client.status()["active_tab"] is None


def test_event_log_tells_the_story():
    store = _start()
    from puppetd import client

    stop = threading.Event()
    store.note_client("testtab", "http://example.test/", "0.2.1", True)
    threading.Thread(target=_fake_browser, args=(store, {}, stop), daemon=True).start()
    client.js("return 1")
    stop.set()
    time.sleep(0.6)
    client.js("return 2", timeout=1)  # nobody polling any more -> timeout
    client.pin("testtab")
    with store._cond:
        store._clients["testtab"]["last_seen"] -= 120
    store.reap()

    kinds = [e["kind"] for e in client.events()["events"]]
    for k in ["daemon.start", "client.connect", "cmd.queued", "cmd.done", "cmd.timeout",
              "pin", "client.gone", "pin.stale"]:
        assert k in kinds, (k, kinds)
    done = next(e for e in client.events()["events"] if e["kind"] == "cmd.done")
    assert done["by"] == "cli" and done["tab"] == "testtab" and done["ok"], done
    assert client.events(kinds="cmd.t")["events"][0]["kind"] == "cmd.timeout"
    last = client.events()["last"]
    assert client.events(since=last)["events"] == []


def test_late_result_is_not_kept():
    store = _start()
    store.put_result("nobody-waiting", {"ok": True, "value": 1})
    assert "nobody-waiting" not in store._results


def _rpc(method, params=None, id_=1, secret=None, bearer=False):
    import json
    import urllib.error
    import urllib.request

    from puppetd import config

    cfg = config.load()
    msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if id_ is not None:
        msg["id"] = id_
    req = urllib.request.Request(f"http://127.0.0.1:{cfg['port']}/mcp", method="POST",
                                 data=json.dumps(msg).encode())
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    sec = secret or cfg["secret"]
    req.add_header(*(("Authorization", f"Bearer {sec}") if bearer else ("X-Puppet-Secret", sec)))
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, None


def _call(tool, **args):
    import json
    st, r = _rpc("tools/call", {"name": tool, "arguments": args})
    res = r["result"]
    text = res["content"][0]["text"]
    try:
        return res["isError"], json.loads(text)
    except ValueError:
        return res["isError"], text


def test_mcp_handshake_and_tools():
    store = _start()
    st, r = _rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "t", "version": "0"}}, bearer=True)
    assert st == 200 and r["result"]["protocolVersion"] == "2025-06-18", r
    assert "one tab receives commands" in r["result"]["instructions"]
    assert _rpc("notifications/initialized", id_=None)[0] == 202
    assert _rpc("tools/list", secret="nope")[0] == 401
    names = [t["name"] for t in _rpc("tools/list")[1]["result"]["tools"]]
    assert {"browser_navigate", "browser_snapshot", "feed_read", "events"} <= set(names), names
    assert _rpc("nope/nope")[1]["error"]["code"] == -32601

    stop = threading.Event()
    threading.Thread(target=_fake_browser, args=(store, {"return 6*7": 42}, stop), daemon=True).start()
    err, v = _call("browser_eval", code="return 6*7")
    stop.set()
    assert not err and v == 42, v
    err, v = _call("browser_eval", code="x", nonsense=1)
    assert err and "bad arguments" in v, v
    done = [e for e in store.events.since(0) if e["kind"] == "cmd.done"]
    assert done and done[-1]["by"] == "mcp", done


def test_mcp_feed_tools():
    _start()
    from puppetd import config

    _set_rules(FB_RULES)
    secret = config.load()["secret"]
    page = {"url": "https://www.facebook.com/marketplace/item/9", "title": "Porsche 911",
            "textHash": "z", "html": "<html><head><script>var x=1</script></head><body>"
                                     "<h1>Porsche 911</h1><p>$45,000 &amp; clean</p></body></html>"}
    saved = _http("POST", "/feed", page, secret)[1]
    err, recent = _call("feed_recent", site="fb")
    assert not err and recent[-1]["file"] == saved["file"], recent
    err, doc = _call("feed_read", file=saved["file"])
    assert not err and "$45,000 & clean" in doc["content"] and "var x" not in doc["content"], doc
    err, v = _call("feed_read", file="../../etc/passwd")
    assert err, v
    err, v = _call("feed_rules_set", rules={"sites": [{"name": "x"}]})
    assert err and "hostSuffix" in v, v
    err, v = _call("feed_rules_set", rules={**FB_RULES, "sites": FB_RULES["sites"] + [
        {"name": "cl", "hostSuffix": "craigslist.org"}]})
    assert not err and v["sites"] == ["fb", "cl"], v
    st, info = _http("GET", "/info", secret=secret)
    assert st == 200 and "browser_navigate" in info, st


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
