"""The daemon: a small threaded HTTP server bridging the CLI and the userscript.

Endpoints
---------
Browser (userscript) side:
  GET  /poll            long-poll; returns {id, code} or 204 when idle
  POST /capture         {url, ts, tab, title, html} -> stored in history
  POST /result          {id, ok, value|error} -> wakes the blocked CLI

CLI side:
  POST /js              {code, timeout} -> blocks, returns {ok, value|error}
  GET  /status          liveness + last known url
  GET  /history/last
  GET  /history/list
  GET  /history/get?id=N

Every request must carry the shared secret in the ``X-Puppet-Secret`` header.
CORS is permissive so the dev harness (plain ``fetch`` from a fixture origin) works;
that is safe because the daemon binds to one interface and requires the secret.
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .store import Store

# How long the userscript's /poll hangs before we tell it to re-poll.
POLL_TIMEOUT = 25.0

# Verbose per-request tracing (method/path/tab/version/secret) — opt-in.
TRACE = bool(os.environ.get("PUPPET_TRACE"))


def make_handler(store: Store, secret: str):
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

        def _auth(self) -> bool:
            got = self.headers.get("X-Puppet-Secret")
            if got != secret:
                if TRACE:
                    print(f"[puppet] 401 {self.command} {self.path} "
                          f"secret={'<missing>' if got is None else got[:8]+'…'} "
                          f"expected={secret[:8]}…", file=sys.stderr, flush=True)
                self._send(401, {"error": "unauthorized"})
                return False
            return True

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            return json.loads(raw or b"{}")

        # ---- routes ----
        def do_OPTIONS(self):
            self._trace()
            self._send(204)

        def _trace(self):
            if not TRACE:
                return
            got = self.headers.get("X-Puppet-Secret")
            print(f"[puppet] {self.command} {self.path} "
                  f"tab={self.headers.get('X-Puppet-Tab', '-')} "
                  f"ver={self.headers.get('X-Puppet-Ver', '-')} "
                  f"secret={'<none>' if got is None else got[:8]+'…'}",
                  file=sys.stderr, flush=True)

        def do_GET(self):
            self._trace()
            u = urlparse(self.path)
            path = u.path
            qs = parse_qs(u.query)
            # Serve the installable userscript without auth (it has no secret to
            # send yet) — this is how the browser installs/auto-updates it.
            if path == "/puppet.user.js":
                from . import config as _cfg
                from . import userscript as _us
                c = _cfg.load()
                adv = c.get("advertise") or c.get("host", "127.0.0.1")
                daemon_url = f"http://{adv}:{c.get('port', 8787)}"
                body = _us.build(daemon_url, secret, c.get("match", "*://*/*")).encode()
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not self._auth():
                return
            if path == "/poll":
                cmd = store.poll(
                    POLL_TIMEOUT,
                    self.headers.get("X-Puppet-Tab"),
                    self.headers.get("X-Puppet-Visible") == "true",
                    self.headers.get("X-Puppet-Url"),
                )
                self._send(200 if cmd else 204, cmd)
            elif path == "/pin":
                # ?tab=<id> to claim, ?tab= (empty) or absent to release
                tabid = (qs.get("tab") or [""])[0].strip() or None
                return self._send(200, store.pin(tabid))
            elif path == "/status":
                # Pass the @match globs so status() can tell "no tab" apart from
                # "navigated somewhere the userscript does not cover".
                from . import config as _cfg
                m = _cfg.load().get("match")
                globs = [m] if isinstance(m, str) else (m or None)
                self._send(200, store.status(globs))
            elif path == "/history/last":
                self._send(200, store.history_last())
            elif path == "/history/list":
                self._send(200, {"history": store.history_list()})
            elif path == "/history/get":
                qs = parse_qs(u.query)
                try:
                    cid = int(qs.get("id", ["0"])[0])
                except ValueError:
                    self._send(400, {"error": "bad id"})
                    return
                self._send(200, store.history_get(cid))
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
            else:
                self._send(404, {"error": "not found"})

    return Handler


def serve(host: str, port: int, store: Store, secret: str):
    httpd = ThreadingHTTPServer((host, port), make_handler(store, secret))
    httpd.daemon_threads = True
    httpd.serve_forever()
    return httpd
