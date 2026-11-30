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
  POST /navigate        {url, timeout} -> blocks until the new page attached:
                        {ok, tab, url (where it landed), title}
  GET  /status          liveness + last known url + feed summary
  GET  /pin?tab=ID
  GET  /history/last
  GET  /history/list
  GET  /history/get?id=N
  GET  /feed/index      the feed manifest (JSON lines)
  GET  /feed/recent?n=N
  POST /pause {on: bool}   the kill switch: while on, nothing is driven, captured or logged
  POST /purge {apply?}     drop history + events from pages no longer in scope (dry run first)
  GET  /events?since=ID&n=N&kind=a,b   the event log (clients, commands, captures,
                        feed, pins, auth failures); `since` is a cursor for tailing

Callers may name themselves with ``X-Puppet-Client`` (cli, ui, mcp, ...) so the event
log shows who issued each command.

Pipeline (inverted control — workers pull, see pipeline.py):
  GET  /pipeline                       stage counts
  GET  /pipeline/stages                POST /pipeline/stages {stages: [...]}
  POST /pipeline/claim                 {stage?, n?, wait?, worker?} -> {items: [...]}
  POST /pipeline/submit                {token, output?, disposition?, error?}
  POST /pipeline/replay                {stage, site?, since?, until?, disposition?, states?, captures?}
  GET  /pipeline/outputs?stage=S&since=SEQ&n=N[&disposition=D]
  GET  /pipeline/failures?stage=S

LLM side:
  POST /mcp             MCP (streamable HTTP, JSON responses) — see mcp.py
  GET  /info            how to drive it, as markdown (the MCP instructions + tool list)

Install:
  GET  /?k=SECRET                 status + install/update page (live: tabs, script
                                  versions, feed rules, recent captures)
  GET  /tether.user.js?k=SECRET   the userscript, generated per request

One secret authenticates everything: the ``X-Puppet-Secret`` header (or
``Authorization: Bearer``) on every API request, or ``?k=`` on the two install routes (a browser following a link cannot send
a header, and the script embeds the secret, so it must not be served without it).
CORS is permissive so the dev harness (plain ``fetch`` from a fixture origin) works;
that is safe because the daemon binds to one interface and requires the secret.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import config as _cfg
from . import mcp as _mcp
from . import userscript as _us
from .feed import Feed
from .pipeline import Pipeline, PipelineError
from .store import Store

# How long the userscript's /poll hangs before we tell it to re-poll.
POLL_TIMEOUT = 25.0

# Verbose per-request tracing (method/path/tab/version) — opt-in.
TRACE = bool(os.environ.get("PUPPET_TRACE"))

MAX_BODY = 64 * 1024 * 1024
HOST_OK = re.compile(r"^[A-Za-z0-9._\-]+(:[0-9]{1,5})?$")

PAGE = Path(__file__).resolve().parent / "web" / "index.html"


def make_handler(store: Store, secret: str, feed: Feed, pipeline: Pipeline):
    mcp_tools = _mcp.Tools(store, feed, pipeline)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # silence default stderr logging
            pass

        # ---- helpers ----
        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, X-Puppet-Secret, X-Puppet-Tab, X-Puppet-Ver, "
                             "X-Puppet-Visible, X-Puppet-Url, X-Puppet-Client, X-Puppet-Prev, "
                             "Authorization, Mcp-Session-Id, Mcp-Protocol-Version")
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
            auth = self.headers.get("Authorization") or ""
            if got is None and auth.lower().startswith("bearer "):
                got = auth[7:].strip()
            if got is None and qs is not None:
                got = (qs.get("k") or [None])[0]
            if not _cfg.secret_ok({"secret": secret}, got):
                store.events.emit("auth.fail", path=urlparse(self.path).path,
                                  remote=self.client_address[0],
                                  why="missing" if got is None else "wrong secret")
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

        def _script(self, c) -> str:
            return _us.build(self._daemon_url(c), secret, _cfg.control_globs(c),
                             feed.scopes(), state_path=store.root / "script.json")

        def _in_scope(self, c, url) -> bool:
            return _cfg.control_scoped(c, url) or feed.resolve(url) is not None

        def _note_client(self, c):
            # Off-list pages (a stale script with a wider @match) are not recorded at all — not
            # as clients, not in the event log. Neither is anything while paused.
            tab = self.headers.get("X-Puppet-Tab")
            url = self._tab_url()
            if tab and not _cfg.paused() and self._in_scope(c, url):
                store.note_client(tab, url, self.headers.get("X-Puppet-Ver"),
                                  _cfg.control_scoped(c, url),
                                  prev=self.headers.get("X-Puppet-Prev"))

        def _browser_ok(self) -> bool:
            """Gate for the browser-facing routes while the kill switch is on."""
            if _cfg.paused():
                self._send(403, {"error": "paused"})
                return False
            return True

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

            if path == "/favicon.ico":  # browsers ask unprompted; not an auth failure
                return self._send(204)
            # Install routes: authenticated by ?k= since a browser follows a plain link.
            if path in (_us.SCRIPT_PATH, "/", "/index.html"):
                if not self._auth(qs):
                    return
                if path == _us.SCRIPT_PATH:
                    return self._raw(200, self._script(c).encode(),
                                     "text/javascript; charset=utf-8")
                boot = {"daemon": self._daemon_url(c),
                        "install": _us.install_url(self._daemon_url(c), secret),
                        "config": str(_cfg.config_path())}
                # `</` must not appear inside the inline <script>.
                page = PAGE.read_text().replace(
                    "/*BOOT*/null", json.dumps(boot).replace("</", "<\\/"), 1)
                return self._raw(200, page.encode(), "text/html; charset=utf-8")

            if not self._auth():
                return
            self._note_client(c)
            if path == "/mcp":
                # No server-initiated stream; the spec allows 405 here.
                self.send_response(405)
                self._cors()
                self.send_header("Allow", "POST")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/info":
                return self._raw(200, _mcp.info_markdown().encode(), "text/markdown; charset=utf-8")
            if path == "/config":
                url = self._tab_url()
                if _cfg.paused() or not self._in_scope(c, url):
                    # Idle: no control, no feed. `paused` lets the page say why.
                    return self._send(200, {"control": False, "paused": _cfg.paused(),
                                            "feed": {**feed.client_config(None), "site": None}})
                self._send(200, {"control": _cfg.control_scoped(c, url),
                                 "feed": feed.client_config(url)})
            elif path == "/poll":
                if not self._browser_ok() or not self._control_ok(c):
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
                              "captures": feed.count(),
                              "sites": feed.rules().get("sites") or []}
                st["script"] = {"version": _us.version_of(self._script(c))}
                st["clients"] = store.clients()
                st["paused"] = _cfg.paused()
                st["control_everywhere"] = _cfg.everywhere(_cfg.control_globs(c))
                st["control_globs"] = _cfg.control_globs(c)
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
            elif path == "/events":
                def num(k, d):
                    try:
                        return int(qs.get(k, [d])[0])
                    except ValueError:
                        return d
                kinds = [k for k in (qs.get("kind", [""])[0]).split(",") if k] or None
                self._send(200, {"events": store.events.since(num("since", 0), num("n", 200), kinds),
                                 "last": store.events.last_id()})
            elif path.startswith("/pipeline"):
                try:
                    if path == "/pipeline":
                        return self._send(200, pipeline.status())
                    if path == "/pipeline/stages":
                        return self._send(200, {"stages": pipeline.stages(),
                                                "file": str(pipeline.stages_path)})
                    stage = qs.get("stage", [""])[0]
                    if path == "/pipeline/outputs":
                        return self._send(200, pipeline.outputs(
                            stage, int(qs.get("since", ["0"])[0]), int(qs.get("n", ["100"])[0]),
                            qs.get("disposition", [None])[0]))
                    if path == "/pipeline/failures":
                        return self._send(200, {"failures": pipeline.failures(stage)})
                except (PipelineError, ValueError) as e:
                    return self._send(400, {"error": str(e)})
                self._send(404, {"error": "not found"})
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
            self._note_client(_cfg.load())
            if path == "/mcp":
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    return self._send(413, {"error": "too large"})
                code, out = _mcp.handle(self.rfile.read(n) if n else b"", mcp_tools)
                return self._send(code, out)
            try:
                body = self._read_json()
            except Exception as e:
                self._send(400, {"error": f"bad json: {e}"})
                return
            if path in ("/capture", "/feed", "/result") and not self._browser_ok():
                return
            if path == "/pause":
                on = bool(body.get("on", True))
                _cfg.set_paused(on)
                store.events.emit("pause" if on else "resume", by=self.headers.get("X-Puppet-Client"))
                return self._send(200, {"paused": on})
            if path == "/purge":
                c2 = _cfg.load()
                return self._send(200, store.purge(lambda url: self._in_scope(c2, url),
                                                   apply=bool(body.get("apply"))))
            if path == "/js":
                code = body.get("code", "")
                timeout = float(body.get("timeout", 30))
                self._send(200, store.enqueue(code, timeout,
                                              by=self.headers.get("X-Puppet-Client")))
            elif path == "/navigate":
                self._send(200, store.navigate(str(body.get("url") or ""),
                                               float(body.get("timeout", 30)),
                                               by=self.headers.get("X-Puppet-Client")))
            elif path.startswith("/pipeline/"):
                by = self.headers.get("X-Puppet-Client") or "api"
                try:
                    if path == "/pipeline/claim":
                        items = pipeline.claim(body.get("stage"), int(body.get("n", 1)),
                                               body.get("worker") or by, float(body.get("wait", 0)),
                                               body.get("leaseSec"))
                        return self._send(200, {"items": items})
                    if path == "/pipeline/submit":
                        return self._send(200, pipeline.submit(
                            str(body.get("token") or ""), body.get("output"),
                            body.get("disposition"), body.get("error")))
                    if path == "/pipeline/replay":
                        args = {k: body.get(k) for k in ("site", "since", "until", "disposition",
                                                         "states", "captures")}
                        return self._send(200, pipeline.replay(
                            str(body.get("stage") or ""), all_versions=bool(body.get("allVersions")), **args))
                    if path == "/pipeline/stages":
                        return self._send(200, {"stages": pipeline.set_stages(body)})
                except (PipelineError, ValueError, TypeError) as e:
                    return self._send(400, {"error": str(e)})
                self._send(404, {"error": "not found"})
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
                    pipeline.sync()
                store.events.emit(f"feed.{res.get('status')}", tab=self.headers.get("X-Puppet-Tab"),
                                  site=res.get("site"), url=body.get("url"),
                                  trigger=body.get("trigger"), bytes=res.get("bytes"),
                                  againIn=res.get("againIn"), file=res.get("file"))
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


def make_pipeline(cfg: dict, feed: Feed, store: Store) -> Pipeline:
    stages, db = _cfg.pipeline_paths(cfg)
    return Pipeline(feed, stages, db, store.events)


def serve(host: str, port: int, store: Store, secret: str, feed: Feed | None = None):
    cfg = _cfg.load()
    feed = feed or make_feed(cfg)
    pipeline = make_pipeline(cfg, feed, store)
    pipeline.sync()  # backfill captures saved while the daemon was down
    httpd = ThreadingHTTPServer((host, port), make_handler(store, secret, feed, pipeline))
    httpd.daemon_threads = True

    def reaper():
        while True:
            time.sleep(5)
            store.reap()
    threading.Thread(target=reaper, daemon=True).start()
    store.events.emit("daemon.start", host=host, port=port, feed=str(feed.root))
    httpd.serve_forever()
    return httpd
