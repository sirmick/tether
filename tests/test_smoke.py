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
    # In scope via the feed rule; not driveable (control is opt-in, and nothing is opted in).
    assert cl and cl[0]["tab"] == "t1" and cl[0]["ver"] == "0.2.1" and cl[0]["control"] is False, cl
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


STAGES = {"stages": [
    {"name": "classify", "site": ["fb"], "input": "text", "instructions": "listing or other?",
     "schema": {"type": "object", "required": ["kind"],
                "properties": {"kind": {"enum": ["listing", "other"]}}},
     "dispositionFrom": "kind"},
    {"name": "extract", "after": "classify", "afterDisposition": ["listing"], "input": "none",
     "instructions": "price?", "schema": {"type": "object", "required": ["price"],
                                          "properties": {"price": {"type": "integer"}}}},
]}


def _feed_page(secret, n, body):
    page = {"url": f"https://www.facebook.com/marketplace/item/{n}", "title": f"t{n}",
            "textHash": f"h{n}", "html": f"<html><body><p>{body}</p></body></html>"}
    return _http("POST", "/feed", page, secret)[1]


def _pl(method, path, body=None):
    from puppetd import config
    return _http(method, path, body, config.load()["secret"])


def test_pipeline_flow():
    _start()
    from puppetd import config

    _set_rules({**FB_RULES, "minRecaptureSec": 0})
    secret = config.load()["secret"]
    _feed_page(secret, 1, "Porsche 911 for sale $45000")
    _feed_page(secret, 2, "Marketplace home")
    assert _pl("POST", "/pipeline/stages", STAGES)[0] == 200

    st = {s["name"]: s for s in _pl("GET", "/pipeline")[1]["stages"]}
    assert st["classify"]["pending"] == 2 and st["extract"]["eligible"] == 0, st

    items = _pl("POST", "/pipeline/claim", {"stage": "classify", "n": 5})[1]["items"]
    assert len(items) == 2 and "Porsche 911" in items[0]["content"], items
    assert _pl("POST", "/pipeline/claim", {"stage": "classify"})[1]["items"] == []  # all leased

    a, b = items
    code, r = _pl("POST", "/pipeline/submit", {"token": a["token"], "output": {"kind": "car"}})
    assert code == 400 and "not one of" in r["error"], r                     # schema enforced...
    assert _pl("POST", "/pipeline/submit", {"token": a["token"], "output": {"kind": "listing"}})[1]["state"] == "done"
    assert _pl("POST", "/pipeline/submit", {"token": b["token"], "output": {"kind": "other"}})[1]["state"] == "done"

    st = {s["name"]: s for s in _pl("GET", "/pipeline")[1]["stages"]}
    assert st["classify"]["dispositions"] == {"listing": 1, "other": 1}, st
    assert st["extract"]["eligible"] == 1 and st["extract"]["pending"] == 1, st  # only the listing

    ex = _pl("POST", "/pipeline/claim", {"stage": "extract"})[1]["items"][0]
    assert ex["upstream"]["output"] == {"kind": "listing"} and "content" not in ex, ex
    _pl("POST", "/pipeline/submit", {"token": ex["token"], "output": {"price": 45000}})

    out = _pl("GET", "/pipeline/outputs?stage=extract")[1]
    assert [i["output"] for i in out["items"]] == [{"price": 45000}], out
    assert _pl("GET", f"/pipeline/outputs?stage=extract&since={out['cursor']}")[1]["items"] == []

    # replay just the 'other' one (nothing downstream of it)
    r = _pl("POST", "/pipeline/replay", {"stage": "classify", "disposition": "other"})[1]
    assert r["reset"] == 1 and r["downstream"] == 0, r
    again = _pl("POST", "/pipeline/claim", {"stage": "classify"})[1]["items"]
    assert len(again) == 1 and again[0]["capture"]["url"].endswith("/2"), again

    # editing the instructions re-queues everything at a new version
    v1 = st["classify"]["version"]
    edited = {"stages": [dict(STAGES["stages"][0], instructions="be stricter"), STAGES["stages"][1]]}
    _pl("POST", "/pipeline/stages", edited)
    st2 = {s["name"]: s for s in _pl("GET", "/pipeline")[1]["stages"]}
    assert st2["classify"]["version"] != v1 and st2["classify"]["pending"] == 2, st2
    # ...and the change cascades: extract's version moves with its upstream
    assert st2["extract"]["version"] != st["extract"]["version"], (st, st2)

    # replaying a listing's classification also resets its extraction
    _pl("POST", "/pipeline/stages", STAGES)   # back to v1, where both are done
    r = _pl("POST", "/pipeline/replay", {"stage": "classify", "disposition": "listing"})[1]
    assert r["reset"] == 1 and r["downstream"] == 1, r


def test_pipeline_leases_and_backfill():
    store = _start()
    import json
    import threading as th

    from puppetd import config
    from puppetd.daemon import make_feed

    _set_rules({**FB_RULES, "minRecaptureSec": 0})
    secret = config.load()["secret"]
    _feed_page(secret, 1, "one")
    stages_path, db = config.pipeline_paths(config.load())
    stages_path.write_text(json.dumps({"stages": [{"name": "s", "maxAttempts": 2, "leaseSec": 0.2}]}))

    # A fresh ledger over an existing feed backfills from index.jsonl.
    from puppetd.pipeline import Pipeline
    pl = Pipeline(make_feed(config.load()), stages_path, db.with_name("fresh.db"), store.events)
    assert pl.sync() == 1 and pl.status()["captures"] == 1

    assert len(pl.claim("s")) == 1
    time.sleep(0.3)
    assert len(pl.claim("s")) == 1          # lease lapsed -> claimable again (attempt 2)
    time.sleep(0.3)
    assert pl.claim("s") == []              # attempts exhausted -> failed
    assert pl.status()["stages"][0]["failed"] == 1
    assert pl.failures("s")[0]["attempts"] == 2

    # A long-polling claim wakes when a new capture lands.
    got = []
    t = th.Thread(target=lambda: got.extend(pl.claim("s", wait=5)))
    t.start()
    time.sleep(0.3)
    _feed_page(secret, 2, "two")
    t.join(6)
    assert got and got[0]["capture"]["url"].endswith("/2"), got


def test_exec_worker():
    _start()
    from puppetd import config, worker

    _set_rules({**FB_RULES, "minRecaptureSec": 0})
    secret = config.load()["secret"]
    _feed_page(secret, 1, "Porsche 911 $45000")
    _feed_page(secret, 2, "nothing to see")
    _pl("POST", "/pipeline/stages", STAGES)
    classify = ("python3 -c \"import json,sys; i=json.load(sys.stdin); "
                "print(json.dumps({'kind': 'listing' if '911' in i['content'] else 'other'}))\"")
    assert worker.run(stage="classify", exec_cmd=classify, once=True) == 2
    failing = "echo boom >&2; exit 3"
    assert worker.run(stage="extract", exec_cmd=failing, once=True) == 1
    st = {s["name"]: s for s in _pl("GET", "/pipeline")[1]["stages"]}
    assert st["classify"]["dispositions"] == {"listing": 1, "other": 1}, st
    assert st["extract"]["pending"] == 1, st      # first failure -> retry, not failed
    fails = _pl("GET", "/pipeline/failures?stage=extract")[1]["failures"]
    assert fails == [], fails


def _browser(path, url, tab="tb", method="GET", body=None):
    """A request as the userscript makes it: secret + tab id + the page's URL."""
    import json
    import urllib.error
    import urllib.request

    from puppetd import config

    cfg = config.load()
    req = urllib.request.Request(f"http://127.0.0.1:{cfg['port']}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    for k, v in {"X-Puppet-Secret": cfg["secret"], "X-Puppet-Tab": tab, "X-Puppet-Ver": "1",
                 "X-Puppet-Url": url, "Content-Type": "application/json"}.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None


def test_nothing_is_in_scope_by_default():
    _start()
    from urllib.parse import quote

    from puppetd import client, config

    secret = config.load()["secret"]
    js = _http("GET", f"/tether.user.js?k={quote(secret)}")[1]
    matches = [l for l in js.splitlines() if l.startswith("// @match")]
    assert matches == ["// @match        *://tether.invalid/*"], matches
    assert '"allow": {"globs": [], "feeds": []}' in js
    st, conf = _browser("/config", "https://www.reddit.com/r/x")
    assert st == 200 and conf["control"] is False and conf["feed"]["site"] is None, conf
    assert client.status()["clients"] == []          # an off-list page leaves no trace
    assert not any(e.get("url") for e in client.events()["events"])


def test_off_list_pages_are_not_recorded():
    _start()
    from puppetd import client, config

    cfg = config.load()
    cfg["match"] = ["*://*.carfax.com/*"]
    config.save(cfg)
    _browser("/config", "https://www.carfax.com/vdp/1", tab="good")
    _browser("/config", "https://duckduckgo.com/?q=secret", tab="bad")
    st, _ = _browser("/capture", "https://duckduckgo.com/?q=secret", tab="bad", method="POST",
                     body={"url": "https://duckduckgo.com/?q=secret", "html": "<p>x</p>"})
    assert st == 403
    tabs = [c["tab"] for c in client.status()["clients"]]
    assert tabs == ["good"], tabs
    assert "duckduckgo" not in json_dumps(client.events()["events"])


def json_dumps(x):
    import json
    return json.dumps(x)


def test_pause_is_a_kill_switch():
    store = _start()
    from puppetd import client, config

    cfg = config.load()
    cfg["match"] = ["*://*.carfax.com/*"]
    config.save(cfg)
    _set_rules(FB_RULES)
    assert _http("POST", "/pause", {"on": True}, cfg["secret"])[1] == {"paused": True}
    st, conf = _browser("/config", "https://www.carfax.com/vdp/1")
    assert conf["control"] is False and conf["paused"] is True, conf
    assert _browser("/poll", "https://www.carfax.com/vdp/1")[0] == 403
    page = {"url": "https://www.facebook.com/marketplace/item/1", "textHash": "a", "html": "<p>porsche</p>"}
    assert _browser("/feed", page["url"], method="POST", body=page)[0] == 403
    assert client.status()["paused"] is True and client.status()["clients"] == []
    _http("POST", "/pause", {"on": False}, cfg["secret"])
    assert _browser("/feed", page["url"], method="POST", body=page)[1]["status"] == "saved"
    kinds = [e["kind"] for e in store.events.since(0)]
    assert "pause" in kinds and "resume" in kinds


def test_purge_forgets_out_of_scope_pages():
    store = _start()
    from puppetd import client, config

    cfg = config.load()
    cfg["match"] = ["*://*/*"]                        # the old, too-wide default
    config.save(cfg)
    for tab, url in [("a", "https://www.carfax.com/vdp/1"), ("b", "https://www.reddit.com/r/x")]:
        _browser("/config", url, tab=tab)
        store.add_capture(url, "t", "x", "<html>page</html>", "T", tabid=None)
    store.events.emit("client.navigate", tab="b", url="https://www.reddit.com/r/y")
    cfg["match"] = ["*://*.carfax.com/*"]             # narrow it...
    config.save(cfg)
    dry = _http("POST", "/purge", {}, cfg["secret"])[1]
    assert dry["applied"] is False and dry["history"] == 1 and dry["hosts"] == ["www.reddit.com"], dry
    assert len(store.history_list()) == 2             # dry run changed nothing
    files = [e["file"] for e in store.history_list()]
    res = _http("POST", "/purge", {"apply": True}, cfg["secret"])[1]
    assert res["applied"] and res["history"] == 1 and res["events"] >= 2, res
    left = store.history_list()
    assert [e["url"] for e in left] == ["https://www.carfax.com/vdp/1"], left
    assert not Path(files[1]).exists() and Path(files[0]).exists()
    assert "reddit" not in json_dumps(client.events()["events"])
    assert "reddit" not in json_dumps(client.status()["clients"])
    assert "reddit" not in store.events.path.read_text()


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
