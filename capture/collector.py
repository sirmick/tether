#!/usr/bin/env python3
"""Local capture collector for the passive-capture userscript.

Listens on one interface and stores whatever the browser posts, as a raw
append-only feed. Nothing here fetches, navigates or logs in — it is a dumb sink
for pages the human already had open, and it does not understand any site.

Parsing is deliberately a separate offline step (see build_fb_grove.py), for the
same reason the puppet crawlers are separate from build_grove.py: the capture is
expensive and manual, so it should be stored once and re-parsed as often as the
parser improves. Re-tuning what a listing means must never require re-browsing —
or worse, reinstalling the userscript.

    GROVE_CACHE=_cache python3 bin/collector.py                 # loopback
    GROVE_CACHE=_cache python3 bin/collector.py --host 10.0.0.5 # reachable LAN iface

Endpoints:
    GET  /                          install page
    GET  /passive-capture.user.js   the userscript, generated for the requesting host
    GET  /config                    site + term config the script runs on
    GET  /captures                  the feed manifest (JSON lines)
    GET  /health
    POST /capture                   {"status": "saved"|"duplicate", ...}
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

CACHE = Path(os.environ.get("GROVE_CACHE", "_cache"))
CAPTURE_ROOT = CACHE / "captures"
CONFIG_PATH = CACHE / "capture_config.json"
SCRIPT_PATH = Path(__file__).resolve().parent / "passive-capture.user.js"

MAX_BODY = 64 * 1024 * 1024
SAFE = re.compile(r"[^a-z0-9]+")
HOST_OK = re.compile(r"^[A-Za-z0-9._\-]+(:[0-9]{1,5})?$")

NOTIFY = False

# Terms and site rules live here, not in the userscript, so tuning what gets
# captured is a file edit on this side — never a reinstall in the browser.
DEFAULT_CONFIG = {
    "settleMs": 1500,
    "maxSettleMs": 15000,
    "pollMs": 500,
    "minRecaptureSec": 900,
    "notify": "notification",
    "sites": [
        {
            "name": "fb-marketplace",
            "hostSuffix": "facebook.com",
            "pathPrefix": "/marketplace/",
            "terms": ["porsche", "911", "carrera", "turbo"],
            "mode": "any",
            "auto": True,
            "minChars": 2000,
        },
        {
            "name": "autotempest",
            "hostSuffix": "autotempest.com",
            "pathPrefix": "/",
            "terms": ["porsche"],
            "mode": "any",
            "auto": False,
            "minChars": 2000,
        },
    ],
}


def load_config() -> dict:
    """Read the config, creating it from defaults on first run."""
    if not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n", encoding="utf-8")
        return json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"!! {CONFIG_PATH} is not valid JSON ({exc}); using built-in defaults")
        return json.loads(json.dumps(DEFAULT_CONFIG))


def slugify(text: str, limit: int = 60) -> str:
    s = SAFE.sub("-", (text or "").lower()).strip("-")
    return (s[:limit].rstrip("-")) or "page"


def name_from_url(url: str) -> str:
    """Filenames come from the URL, not the title.

    An SPA's <title> is often useless — every Facebook page is "(1) Facebook" —
    so titles produce a directory of identical names.
    """
    try:
        u = urlsplit(url)
    except Exception:
        return "page"
    parts = [p for p in u.path.split("/") if p and p not in ("search",)]
    tail = "-".join(parts[-2:]) if parts else ""
    # Keep only params that say what was searched; drop the referral/tracking
    # noise, which otherwise dominates the filename.
    keep = []
    for pair in u.query.split("&"):
        k, _, v = pair.partition("=")
        if k in ("query", "q", "search", "make", "model") and v:
            keep.append(v)
    q = "-".join(keep)
    return slugify(f"{tail}-{q}" if q else tail) or "page"


def desktop_notify(title: str, body: str) -> None:
    """Best-effort desktop notification; silently does nothing without a display."""
    if not NOTIFY:
        return
    exe = shutil.which("notify-send")
    if not exe or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    try:
        subprocess.Popen(
            [exe, "-a", "grove-capture", "-t", "5000", title, body],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def site_dir(site: str) -> Path:
    d = CAPTURE_ROOT / slugify(site, 40)
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_seen(d: Path) -> dict:
    f = d / "seen.json"
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {}


def render_userscript(host: str) -> str:
    """Serve the on-disk script with its collector URL bound to `host`.

    Installing from http://192.168.2.102:8899/... must post back to that address,
    not to the browser's own loopback — which is the whole difficulty when the
    browser and the grove are on different machines. So the script is generated
    per request rather than served statically, the way puppet does it.
    """
    src = SCRIPT_PATH.read_text(encoding="utf-8")
    bare = host.split(":")[0]
    src = re.sub(r"const COLLECTOR = '[^']*';",
                 f"const COLLECTOR = 'http://{host}';", src, count=1)
    if bare not in ("127.0.0.1", "localhost"):
        src = src.replace("// @connect      127.0.0.1",
                          f"// @connect      {bare}\n// @connect      127.0.0.1", 1)
    src = src.replace(
        "// @run-at       document-idle",
        f"// @downloadURL  http://{host}/passive-capture.user.js\n"
        f"// @updateURL    http://{host}/passive-capture.user.js\n"
        "// @run-at       document-idle", 1)
    return src


INSTALL_PAGE = """<!doctype html><meta charset=utf-8>
<title>Passive Page Capture</title>
<style>body{{font:15px/1.6 system-ui,sans-serif;max-width:38rem;margin:3rem auto;padding:0 1rem}}
code{{background:#f4f4f5;padding:.15em .4em;border-radius:4px}}
a.btn{{display:inline-block;background:#111;color:#fff;padding:.6em 1.1em;border-radius:6px;
text-decoration:none;font-weight:600}}</style>
<h1>Passive Page Capture</h1>
<p>With Violentmonkey or Tampermonkey installed, click to install:</p>
<p><a class=btn href="/passive-capture.user.js">Install userscript</a></p>
<p>Generated for <code>{host}</code>, so captures post back here automatically.</p>
<p>Captures land in <code>{root}</code>; {n} so far.
Terms and site rules live in <code>{cfg}</code> and are fetched at page load —
change them there, no reinstall.</p>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "GroveCollector/1.2"

    # ── plumbing ────────────────────────────────────────────────────────────

    def _send(self, code: int, payload: dict) -> None:
        self._raw(code, json.dumps(payload).encode(), "application/json")

    def _raw(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _host(self) -> str:
        host = (self.headers.get("Host") or "").strip()
        return host if host and HOST_OK.match(host) else f"127.0.0.1:{self.server.server_address[1]}"

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, {})

    def do_HEAD(self) -> None:  # noqa: N802
        ctype = {
            "/passive-capture.user.js": "text/javascript; charset=utf-8",
            "/": "text/html; charset=utf-8",
            "/index.html": "text/html; charset=utf-8",
        }.get(self.path.split("?")[0], "application/json")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ── reads ───────────────────────────────────────────────────────────────

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path.startswith("/health"):
            self._send(200, {"ok": True, "root": str(CAPTURE_ROOT.resolve()),
                             "captures": self.count_captures()})
        elif path == "/config":
            self._send(200, load_config())
        elif path == "/captures":
            idx = CAPTURE_ROOT / "index.jsonl"
            self._raw(200, idx.read_bytes() if idx.exists() else b"", "application/x-ndjson")
        elif path == "/passive-capture.user.js":
            if not SCRIPT_PATH.exists():
                self._send(500, {"error": f"missing {SCRIPT_PATH}"})
                return
            self.log_line(f"serving userscript for {self._host()}")
            self._raw(200, render_userscript(self._host()).encode(),
                      "text/javascript; charset=utf-8")
        elif path in ("/", "/index.html"):
            self._raw(200, INSTALL_PAGE.format(
                host=self._host(), root=str(CAPTURE_ROOT.resolve()),
                n=self.count_captures(), cfg=str(CONFIG_PATH)).encode(),
                "text/html; charset=utf-8")
        else:
            self._send(404, {"error": "not found"})

    def count_captures(self) -> int:
        idx = CAPTURE_ROOT / "index.jsonl"
        if not idx.exists():
            return 0
        return sum(1 for _ in idx.open())

    # ── the feed ────────────────────────────────────────────────────────────

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.startswith("/capture"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send(400, {"error": "bad length"})
            return
        if length <= 0 or length > MAX_BODY:
            self._send(413, {"error": f"body must be 1..{MAX_BODY} bytes"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
        except Exception as exc:
            self._send(400, {"error": f"bad json: {exc}"})
            return

        html = payload.get("html") or ""
        if not html:
            self._send(400, {"error": "no html"})
            return

        site = payload.get("site") or "unknown"
        url = payload.get("url") or ""
        title = payload.get("title") or ""
        # The client hashes body.innerText, not the markup: an SPA rewrites
        # tokens and timestamps on every render, so two captures of identical
        # listings differ in bytes but not in what the human saw.
        text_hash = payload.get("textHash") or ""
        raw = html.encode("utf-8", "replace")
        sha = hashlib.sha256(raw).hexdigest()

        d = site_dir(site)
        seen = load_seen(d)
        # Same key the client uses: where you were, plus what you could see.
        try:
            u = urlsplit(url)
            where = f"{u.path}?{u.query}"
        except Exception:
            where = url
        key = f"{where}|{text_hash or sha}"
        if key in seen:
            self.log_line(f"duplicate  {site}  {url[:70]}")
            self._send(200, {"status": "duplicate", "of": seen[key].get("file")})
            return

        # Text-hash dedupe alone is not enough: a relative timestamp ("listed
        # 2 hours ago") or a notification count shifts innerText, so revisiting
        # one page stored it again and again. Rate-limit per URL too.
        cfg = load_config()
        window = int(cfg.get("minRecaptureSec", 900))
        # Per-URL-shape override: an item page sitting open re-renders every
        # minute and needs a long window; a search page that is being scrolled
        # is a new capture every few seconds and needs a short one.
        for rule in cfg.get("recaptureRules") or []:
            try:
                if re.search(rule.get("urlRegex", ""), url):
                    window = int(rule.get("minRecaptureSec", window))
                    break
            except re.error:
                continue
        manual = (payload.get("trigger") or "auto") == "manual"
        last = seen.get("@" + where, {}).get("at")
        if window and last and not manual:
            try:
                age = (datetime.now().astimezone()
                       - datetime.fromisoformat(last)).total_seconds()
            except Exception:
                age = window + 1
            if age < window:
                self.log_line(f"too-soon   {site}  {age:.0f}s < {window}s  {url[:60]}")
                self._send(200, {"status": "too-soon", "againIn": int(window - age)})
                return

        # Second-granularity timestamps collide when two pages settle together,
        # and the later write would silently clobber the earlier capture.
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        stem = f"{stamp}-{name_from_url(url)}-{sha[:6]}"
        blob = d / f"{stem}.html.gz"
        blob.write_bytes(gzip.compress(raw, 6))

        meta = {
            "site": site, "url": url, "title": title,
            "capturedAt": datetime.now().astimezone().isoformat(),
            "matched": payload.get("matched") or [],
            "trigger": payload.get("trigger") or "auto",
            "sha256": sha, "textHash": text_hash,
            "bytes": len(raw), "storedBytes": blob.stat().st_size,
            "file": str(blob.relative_to(CAPTURE_ROOT)),
        }
        (d / f"{stem}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        seen[key] = {"file": meta["file"], "at": meta["capturedAt"]}
        seen["@" + where] = {"file": meta["file"], "at": meta["capturedAt"]}
        (d / "seen.json").write_text(json.dumps(seen, indent=2), encoding="utf-8")
        with (CAPTURE_ROOT / "index.jsonl").open("a") as fh:
            fh.write(json.dumps(meta) + "\n")

        ratio = len(raw) / max(meta["storedBytes"], 1)
        self.log_line(f"saved      {site}  {len(raw)/1000:.0f} KB -> "
                      f"{meta['storedBytes']/1000:.0f} KB ({ratio:.0f}x)  {url[:60]}")
        desktop_notify(f"captured · {site}", f"{len(raw)/1000:.0f} KB — {title[:80]}")
        self._send(200, {"status": "saved", "file": meta["file"]})

    # ── logging ─────────────────────────────────────────────────────────────

    def log_line(self, msg: str) -> None:
        print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)

    def log_message(self, fmt, *args) -> None:
        # One line per request (client, method, path) so a silent browser can be
        # told apart from a silent script: a /config hit proves the userscript is
        # alive and pointed here even when nothing is captured yet.
        if not self.path.startswith("/health"):
            print(f"[{datetime.now():%H:%M:%S}] {self.client_address[0]} {self.command} "
                  f"{self.path[:80]}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--host", default="127.0.0.1",
                    help="interface to bind; loopback unless the browser is elsewhere")
    ap.add_argument("--notify", action="store_true",
                    help="desktop notification per saved capture (needs notify-send)")
    args = ap.parse_args()

    global NOTIFY
    NOTIFY = args.notify

    CAPTURE_ROOT.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    shown = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    print(f"collector listening on http://{args.host}:{args.port}")
    print(f"  captures -> {CAPTURE_ROOT.resolve()}")
    print(f"  config   -> {CONFIG_PATH} ({len(cfg.get('sites', []))} sites, edit freely)")
    print(f"  install  -> http://{shown}:{args.port}/passive-capture.user.js")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
