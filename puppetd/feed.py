"""The feed: raw page captures stored for offline extraction.

The browser decides only *whether* a page is interesting and ships the raw HTML; this
module stores it. Nothing here understands any site's markup — meaning is applied by an
offline parser reading the stored files, so improving extraction never means re-browsing.

Rules (which sites, which terms, timings) are data in a JSON file, re-read on every
request, so tuning them is a file edit — never a userscript reinstall. Rules are matched
here, server-side, against the URL the tab reports; the script is told the outcome.

Layout under the feed dir (unchanged from the old standalone collector, so existing
parsers keep working):

    index.jsonl                               append-only manifest, one line per capture
    <site>/<ts>-<slug>-<sha6>.html.gz         the page, gzipped
    <site>/<ts>-<slug>-<sha6>.json            url, title, matched terms, hashes, sizes
    <site>/seen.json                          dedupe + recapture ledger
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

SAFE = re.compile(r"[^a-z0-9]+")

DEFAULT_RULES = {
    "settleMs": 1500,
    "maxSettleMs": 15000,
    "pollMs": 500,
    "minRecaptureSec": 900,
    "recaptureRules": [],
    "notify": "notification",
    # Example rule:
    # {"name": "fb-marketplace", "hostSuffix": "facebook.com", "pathPrefix": "/marketplace/",
    #  "urlRegex": null, "terms": ["porsche"], "mode": "any", "auto": true, "minChars": 2000}
    "sites": [],
}

# Fields of a site rule the browser needs; the rest stay server-side.
CLIENT_RULE_KEYS = ("name", "terms", "mode", "auto", "minChars")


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


def site_matches(rule: dict, url: str) -> bool:
    try:
        u = urlsplit(url)
    except Exception:
        return False
    host = str(rule.get("hostSuffix") or "")
    if host and not (u.hostname == host or (u.hostname or "").endswith("." + host)):
        return False
    if rule.get("pathPrefix") and not u.path.startswith(rule["pathPrefix"]):
        return False
    if rule.get("urlRegex"):
        try:
            if not re.search(rule["urlRegex"], url):
                return False
        except re.error:
            return False
    return True


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "head"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section",
             "article", "header", "footer", "ul", "ol", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.out.append(" ".join(data.split()) + " ")

    def text(self):
        import re
        return re.sub(r"\n\s*\n+", "\n\n", "".join(self.out)).strip()


def html_to_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    return p.text()


class Feed:
    def __init__(self, root: Path, rules_path: Path, desktop_notify: bool = False):
        self.root = Path(root)
        self.rules_path = Path(rules_path)
        self.desktop_notify = desktop_notify
        self._lock = threading.Lock()  # seen.json and index.jsonl are read-modify-write

    # ------------------------------------------------------------------- rules
    def rules(self) -> dict:
        """Read the rules, creating them from defaults on first use."""
        if not self.rules_path.exists():
            self.rules_path.parent.mkdir(parents=True, exist_ok=True)
            self.rules_path.write_text(json.dumps(DEFAULT_RULES, indent=2) + "\n")
            return json.loads(json.dumps(DEFAULT_RULES))
        try:
            return json.loads(self.rules_path.read_text(encoding="utf-8"))
        except Exception:
            return json.loads(json.dumps(DEFAULT_RULES))

    def resolve(self, url: str | None, rules: dict | None = None) -> dict | None:
        if not url:
            return None
        rules = rules if rules is not None else self.rules()
        return next((r for r in rules.get("sites") or [] if site_matches(r, url)), None)

    def client_config(self, url: str | None) -> dict:
        """What the script needs for this URL: timings, and the matching rule (or None)."""
        rules = self.rules()
        rule = self.resolve(url, rules)
        return {
            "settleMs": rules.get("settleMs", 1500),
            "maxSettleMs": rules.get("maxSettleMs", 15000),
            "pollMs": rules.get("pollMs", 500),
            "notify": rules.get("notify", "notification"),
            "site": {k: rule.get(k) for k in CLIENT_RULE_KEYS} if rule else None,
        }

    def scopes(self) -> list[dict]:
        """What the browser may send for: {host, path} per rule (path = pathPrefix or "/")."""
        return [{"host": r["hostSuffix"], "path": r.get("pathPrefix") or "/"}
                for r in self.rules().get("sites") or [] if r.get("hostSuffix")]

    def host_suffixes(self) -> list[str]:
        return [r["hostSuffix"] for r in self.rules().get("sites") or [] if r.get("hostSuffix")]

    # --------------------------------------------------------------------- save
    def save(self, payload: dict) -> dict:
        html = payload.get("html") or ""
        if not html:
            return {"status": "error", "error": "no html"}
        url = payload.get("url") or ""
        rules = self.rules()
        rule = self.resolve(url, rules)
        if rule is None:
            # The script only posts when told a rule matched; this catches a stale
            # script or a rule edited away mid-page.
            return {"status": "no-rule"}
        site = rule.get("name") or "unknown"
        title = payload.get("title") or ""
        # The client hashes body.innerText, not the markup: an SPA rewrites
        # tokens and timestamps on every render, so two captures of identical
        # listings differ in bytes but not in what the human saw.
        text_hash = payload.get("textHash") or ""
        raw = html.encode("utf-8", "replace")
        sha = hashlib.sha256(raw).hexdigest()
        manual = (payload.get("trigger") or "auto") == "manual"

        with self._lock:
            d = self.root / slugify(site, 40)
            d.mkdir(parents=True, exist_ok=True)
            seen = self._load_seen(d)
            # Same key the client uses: where you were, plus what you could see.
            try:
                u = urlsplit(url)
                where = f"{u.path}?{u.query}"
            except Exception:
                where = url
            key = f"{where}|{text_hash or sha}"
            if key in seen and not manual:
                return {"status": "duplicate", "site": site, "of": seen[key].get("file")}

            # Text-hash dedupe alone is not enough: a relative timestamp ("listed
            # 2 hours ago") or a notification count shifts innerText, so revisiting
            # one page stored it again and again. Rate-limit per URL too.
            window = int(rules.get("minRecaptureSec", 900))
            # Per-URL-shape override: an item page sitting open re-renders every
            # minute and needs a long window; a search page that is being scrolled
            # is a new capture every few seconds and needs a short one.
            for rr in rules.get("recaptureRules") or []:
                try:
                    if re.search(rr.get("urlRegex", ""), url):
                        window = int(rr.get("minRecaptureSec", window))
                        break
                except re.error:
                    continue
            last = seen.get("@" + where, {}).get("at")
            if window and last and not manual:
                try:
                    age = (datetime.now().astimezone()
                           - datetime.fromisoformat(last)).total_seconds()
                except Exception:
                    age = window + 1
                if age < window:
                    return {"status": "too-soon", "site": site, "againIn": int(window - age)}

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
                "file": str(blob.relative_to(self.root)),
            }
            (d / f"{stem}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
            seen[key] = {"file": meta["file"], "at": meta["capturedAt"]}
            seen["@" + where] = {"file": meta["file"], "at": meta["capturedAt"]}
            (d / "seen.json").write_text(json.dumps(seen, indent=2), encoding="utf-8")
            with (self.root / "index.jsonl").open("a") as fh:
                fh.write(json.dumps(meta) + "\n")

        self._notify(f"captured · {site}", f"{len(raw)/1000:.0f} KB — {title[:80]}")
        return {"status": "saved", "file": meta["file"], "site": site,
                "bytes": meta["bytes"], "storedBytes": meta["storedBytes"]}

    # ------------------------------------------------------------------ reading
    def index_bytes(self) -> bytes:
        idx = self.root / "index.jsonl"
        return idx.read_bytes() if idx.exists() else b""

    def recent(self, limit: int = 20) -> list[dict]:
        lines = self.index_bytes().decode("utf-8", "replace").splitlines()
        out = []
        for line in lines[-limit:]:
            try:
                out.append(json.loads(line))
            except Exception:
                continue
        return out

    def read(self, file: str) -> tuple[str, dict]:
        """A capture's HTML and metadata by its `file` (relative to the feed dir)."""
        root = self.root.resolve()
        p = (root / file).resolve()
        if root not in p.parents or not p.is_file():
            raise FileNotFoundError(file)
        data = p.read_bytes()
        html = (gzip.decompress(data) if p.suffix == ".gz" else data).decode("utf-8", "replace")
        meta_p = Path(str(p).removesuffix(".html.gz").removesuffix(".html") + ".json")
        try:
            meta = json.loads(meta_p.read_text()) if meta_p.exists() else {}
        except ValueError:
            meta = {}
        return html, meta

    def count(self) -> int:
        idx = self.root / "index.jsonl"
        if not idx.exists():
            return 0
        with idx.open() as fh:
            return sum(1 for _ in fh)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _load_seen(d: Path) -> dict:
        f = d / "seen.json"
        if not f.exists():
            return {}
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _notify(self, title: str, body: str) -> None:
        """Best-effort desktop notification; silently does nothing without a display."""
        if not self.desktop_notify:
            return
        exe = shutil.which("notify-send")
        if not exe or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return
        try:
            subprocess.Popen([exe, "-a", "puppet-feed", "-t", "5000", title, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
