"""Build the installable GM userscript (header + config + core.js).

Shared by the CLI (`puppet userscript`) and the daemon's `/tether.user.js` route,
so installing-from-URL and printing-to-file always agree.

Scope is enforced twice. `@match` keeps the browser from injecting the script anywhere else,
and the same allowlist is baked into the script (`allow`), checked before every request: if a
stale install runs wider than the current lists — @match only changes when the script is
updated — it still sends nothing from pages that aren't on them.

One script carries both channels — control (eval commands) and feed (raw page
capture). `@match` is the union of the control globs and the feed rules' hosts; the
daemon decides per URL which channel is live (see /config), so adding a feed rule for
a new domain is a rules edit plus a script update, never a hand-edited header.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from urllib.parse import quote

CORE = Path(__file__).resolve().parent.parent / "userscript" / "core.js"

SCRIPT_PATH = "/tether.user.js"


def install_url(daemon_url: str, secret: str) -> str:
    # The script embeds the secret, so serving it is gated on the secret too —
    # otherwise anyone who can reach the port could fetch it and read the secret.
    return f"{daemon_url.rstrip('/')}{SCRIPT_PATH}?k={quote(secret)}"


def feed_matches(host_suffixes) -> list[str]:
    out = []
    for h in host_suffixes:
        out += [f"*://{h}/*", f"*://*.{h}/*"]
    return out


def stable_version(content: str, state_path: Path | None) -> str:
    """A version that changes exactly when the script's content does.

    Violentmonkey updates when the served version is higher, so it must be monotonic;
    but stamping every request with the time made every check an "update" and left no
    way to tell a stale tab from a current one. So: bump to the current time only when
    the content hash changes, and remember it.
    """
    digest = hashlib.sha256(content.encode()).hexdigest()[:16]
    if state_path is None:
        return f"0.2.{int(time.time())}"
    try:
        state = json.loads(state_path.read_text())
    except Exception:
        state = {}
    if state.get("hash") != digest:
        state = {"hash": digest, "version": f"0.2.{int(time.time())}"}
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state))
    return state["version"]


# With nothing allowed the script must still have a @match; this one can never match.
NOWHERE = "*://tether.invalid/*"


def build(daemon_url: str, secret, match=(), feed_scopes=(),
          version: str | None = None, state_path: Path | None = None) -> str:
    daemon_url = daemon_url.rstrip("/")
    connect_host = daemon_url.split("//", 1)[-1].split("/")[0].split(":")[0]
    # `match` may be a single glob or a list — emit one @match line per entry.
    control = list(match) if isinstance(match, (list, tuple)) else [match]
    # Feed scopes: {host, path}. @match covers the whole host (an SPA can route into the feed
    # path without a page load, and the script must already be there); the baked allowlist
    # keeps the path, so nothing is sent from the rest of the site.
    feeds = [s if isinstance(s, dict) else {"host": s, "path": "/"} for s in feed_scopes]
    hosts = list(dict.fromkeys(f["host"] for f in feeds))
    matches = control + [m for m in feed_matches(hosts) if m not in control]
    allow = {"globs": control, "feeds": feeds}
    cfg_js = json.dumps({"daemon": daemon_url, "secret": secret, "scope": "*", "allow": allow})
    matches = matches or [NOWHERE]
    match_lines = "\n".join(f"// @match        {m}" for m in matches)
    url = install_url(daemon_url, secret)
    header = f"""// ==UserScript==
// @name         tether
// @namespace    tether
// @version      __VERSION__
// @description  Bridge a logged-in tab to the tether daemon: remote control + raw page feed
{match_lines}
// @run-at       document-start
// @noframes
// @grant        GM_xmlhttpRequest
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_registerMenuCommand
// @grant        GM_notification
// @connect      {connect_host}
// @downloadURL  {url}
// @updateURL    {url}
// ==/UserScript==
"""
    body = header + f"\nwindow.__PUPPET_CFG = {cfg_js};\n\n" + CORE.read_text()
    # Hash what the script *does* (code, scope, secret), not the address it was fetched
    # from — otherwise installing via localhost and via the LAN IP would flip-flop it.
    key = json.dumps([CORE.read_text(), matches, allow, secret])
    version = version or stable_version(key, state_path)
    return body.replace("__VERSION__", version, 1)


def version_of(script: str) -> str | None:
    for line in script.splitlines():
        if line.startswith("// @version"):
            return line.split()[-1]
    return None
