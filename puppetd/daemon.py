"""The daemon: a small threaded HTTP server bridging the CLI and the userscript.

Endpoints
---------
Browser (userscript) side:
  GET  /config          what the reporting URL (X-Puppet-Url) gets:
                        {control: bool, feed: {settleMs, ..., site: rule|null}}
  GET  /poll            long-poll; returns {id, code} or 204 when idle (control sites only)
  POST /capture         {url, ts, tab, title, html} -> stored in history (control sites only)
  POST /result          {id, ok, value|error} -> wakes the blocked CLI
  POST /feed            {url, title, matched, trigger, textHash, html}
                        -> {status: saved|duplicate|too-soon|no-rule}

CLI side:
  POST /js              {code, timeout} -> blocks, returns {ok, value|error}
  GET  /status          liveness + last known url + feed summary
  GET  /pin?tab=ID
  GET  /history/last
  GET  /history/list
  GET  /history/get?id=N
  GET  /feed/index      the feed manifest (JSON lines)
  GET  /feed/recent?n=N

Install:
  GET  /?k=SECRET                 install page
  GET  /tether.user.js?k=SECRET   the userscript, generated per request

One secret authenticates everything: the ``X-Puppet-Secret`` header on every API
request, or ``?k=`` on the two install routes (a browser following a link cannot send
a header, and the script embeds the secret, so it must not be served without it).
CORS is permissive so the dev harness (plain ``fetch`` from a fixture origin) works;
that is safe because the daemon binds to one interface and requires the secret.
"""

from __future__ import annotations

import html as _html
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import config as _cfg
from . import userscript as _us
from .feed import Feed
from .store import Store

# How long the userscript's /poll hangs before we tell it to re-poll.
POLL_TIMEOUT = 25.0

# Verbose per-request tracing (method/path/tab/version) — opt-in.
TRACE = bool(os.environ.get("PUPPET_TRACE"))

MAX_BODY = 64 * 1024 * 1024
HOST_OK = re.compile(r"^[A-Za-z0-9._\-]+(:[0-9]{1,5})?$")

INSTALL_PAGE = """<!doctype html><meta charset=utf-8>
<title>tether</title>
<style>body{{font:15px/1.6 system-ui,sans-serif;max-width:38rem;margin:3rem auto;padding:0 1rem}}
code{{background:#f4f4f5;padding:.15em .4em;border-radius:4px}}
a.btn{{display:inline-block;background:#111;color:#fff;padding:.6em 1.1em;border-radius:6px;
text-decoration:none;font-weight:600}}</style>
<h1>tether</h1>
<p>With Violentmonkey or Tampermonkey installed, click to install:</p>
<p><a class=btn href="{script}">Install userscript</a></p>
<p>Generated for <code>{daemon}</code>. It auto-updates from the same URL.</p>
<p>Control on: <code>{control}</code><br>Feed rules: <code>{rules}</code> ({sites} sites,
{n} captures in <code>{feed}</code>) — re-read on every page load, no reinstall.</p>
<p>If you had the old <code>puppet</code> or <code>Passive Page Capture</code> scripts
installed, remove them: this replaces both.</p>
"""


def make_handler(store: Store, secret: str, feed: Feed):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # silence default stderr logging
            pass

        # ---- helpers ----
        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, X-Puppet-Secret, X-Puppet-Tab, X-Puppet-Ver, "
                             "X-Puppet-Visible, X-Puppet-Url")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _raw(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send(self, code: int, obj=None):
            body = b"" if obj is None else json.dumps(obj).encode()
            self.send_response(code)
            self._cors()
            if obj is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _auth(self, qs=None) -> bool:
            got = self.headers.get("X-Puppet-Secret")
            if got is None and qs is not None:
                got = (qs.get("k") or [None])[0]
            if not _cfg.secret_ok({"secret": secret}, got):
                if TRACE:
                    print(f"[puppet] 401 {self.command} {urlparse(self.path).path} "
                          f"secret={'<missing>' if got is None else '<wrong>'}",
                          file=sys.stderr, flush=True)
                self._send(401, {"error": "unauthorized"})
                return False
            return True

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError(f"body over {MAX_BODY} bytes")
            raw = self.rfile.read(n) if n else b""
            return json.loads(raw or b"{}")

        def _tab_url(self):
            return self.headers.get("X-Puppet-Url")

        def _control_ok(self, c) -> bool:
            if _cfg.control_scoped(c, self._tab_url()):
                return True
            self._send(403, {"error": "control not enabled for this URL"})
            return False

        def _daemon_url(self, c) -> str:
            """The address the browser should dial: `advertise` if set, else the host
            it reached us on (validated — it is substituted into the script)."""
            if c.get("advertise"):
                return f"http://{c['advertise']}:{c.get('port', 8787)}"
            host = (self.headers.get("Host") or "").strip()
            if host and HOST_OK.match(host):
                return f"http://{host}"
            return f"http://{c.get('host', '127.0.0.1')}:{c.get('port', 8787)}"

        def _trace(self):
            if not TRACE:
                return
            print(f"[puppet] {self.command} {urlparse(self.path).path} "
                  f"tab={self.headers.get('X-Puppet-Tab', '-')} "
                  f"ver={self.headers.get('X-Puppet-Ver', '-')}",
                  file=sys.stderr, flush=True)

        # ---- routes ----
        def do_OPTIONS(self):
            self._trace()
            self._send(204)

        def do_GET(self):
            self._trace()
            u = urlparse(self.path)
            path = u.path
            qs = parse_qs(u.query)
            c = _cfg.load()

            # Install routes: authenticated by ?k= since a browser follows a plain link.
            if path in (_us.SCRIPT_PATH, "/", "/index.html"):
                if not self._auth(qs):
                    return
                daemon_url = self._daemon_url(c)
                if path == _us.SCRIPT_PATH:
                    body = _us.build(daemon_url, secret, c.get("match", "*://*/*"),
                                     feed.host_suffixes())
                    return self._raw(200, body.encode(), "text/javascript; charset=utf-8")
                rules = feed.rules()
                page = INSTALL_PAGE.format(
                    script=_html.escape(_us.install_url(daemon_url, secret)),
                    daemon=_html.escape(daemon_url),
                    control=_html.escape(", ".join(_cfg.control_globs(c))),
                    rules=_html.escape(str(feed.rules_path)),
                    sites=len(rules.get("sites") or []),
                    n=feed.count(),
                    feed=_html.escape(str(feed.root)))
                return self._raw(200, page.encode(), "text/html; charset=utf-8")

            if not self._auth():
                return
            if path == "/config":
                url = self._tab_url()
                self._send(200, {"control": _cfg.control_scoped(c, url),
                                 "feed": feed.client_config(url)})
            elif path == "/poll":
                if not self._control_ok(c):
                    return
                cmd = store.poll(
                    POLL_TIMEOUT,
                    self.headers.get("X-Puppet-Tab"),
                    self.headers.get("X-Puppet-Visible") == "true",
                    self._tab_url(),
                )
                try:
                    self._send(200 if cmd else 204, cmd)
                except (BrokenPipeError, ConnectionResetError):
                    # The tab went away (navigation, closed) while its poll was
                    # parked; hand the command to whichever tab polls next rather
                    # than losing it and leaving the caller to time out.
                    if cmd:
                        store.requeue(cmd)
            elif path == "/pin":
                # ?tab=<id> to claim, ?tab= (empty) or absent to release
                tabid = (qs.get("tab") or [""])[0].strip() or None
                self._send(200, store.pin(tabid))
            elif path == "/status":
                # Pass the @match globs so status() can tell "no tab" apart from
                # "navigated somewhere the userscript does not cover".
                st = store.status(_cfg.control_globs(c) or None)
                st["feed"] = {"dir": str(feed.root), "rules": str(feed.rules_path),
                              "captures": feed.count()}
                self._send(200, st)
            elif path == "/history/last":
                self._send(200, store.history_last())
            elif path == "/history/list":
                self._send(200, {"history": store.history_list()})
            elif path == "/history/get":
                try:
                    cid = int(qs.get("id", ["0"])[0])
                except ValueError:
                    self._send(400, {"error": "bad id"})
                    return
                self._send(200, store.history_get(cid))
            elif path == "/feed/index":
                self._raw(200, feed.index_bytes(), "application/x-ndjson")
            elif path == "/feed/recent":
                try:
                    n = int(qs.get("n", ["20"])[0])
                except ValueError:
                    n = 20
                self._send(200, {"captures": feed.recent(n)})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            self._trace()
            if not self._auth():
                return
            path = urlparse(self.path).path
            try:
                body = self._read_json()
            except Exception as e:
                self._send(400, {"error": f"bad json: {e}"})
                return
            if path == "/js":
                code = body.get("code", "")
                timeout = float(body.get("timeout", 30))
                self._send(200, store.enqueue(code, timeout))
            elif path == "/capture":
                if not self._control_ok(_cfg.load()):
                    return
                entry = store.add_capture(
                    body.get("url"), body.get("ts"), body.get("tab"),
                    body.get("html"), body.get("title"),
                    tabid=self.headers.get("X-Puppet-Tab"),
                    visible=self.headers.get("X-Puppet-Visible") == "true",
                )
                self._send(200, {"id": entry["id"] if entry else None,
                                 "ignored": entry is None})
            elif path == "/result":
                store.put_result(
                    body.get("id"),
                    {"ok": body.get("ok"), "value": body.get("value"), "error": body.get("error")},
                )
                self._send(200, {"ok": True})
            elif path == "/feed":
                res = feed.save(body)
                code = 400 if res.get("status") == "error" else 200
                if res.get("status") == "saved":
                    print(f"[feed] saved  {res['site']}  {res['bytes']/1000:.0f} KB -> "
                          f"{res['storedBytes']/1000:.0f} KB  {str(body.get('url'))[:70]}",
                          flush=True)
                self._send(code, res)
            else:
                self._send(404, {"error": "not found"})

    return Handler


def make_feed(cfg: dict, desktop_notify: bool | None = None) -> Feed:
    d, r = _cfg.feed_paths(cfg)
    if desktop_notify is None:
        desktop_notify = bool((cfg.get("feed") or {}).get("desktopNotify"))
    return Feed(d, r, desktop_notify)


def serve(host: str, port: int, store: Store, secret: str, feed: Feed | None = None):
    feed = feed or make_feed(_cfg.load())
    httpd = ThreadingHTTPServer((host, port), make_handler(store, secret, feed))
    httpd.daemon_threads = True
    httpd.serve_forever()
    return httpd
