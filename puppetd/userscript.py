"""Build the installable GM userscript (header + config + core.js).

Shared by the CLI (`puppet userscript`) and the daemon's `/tether.user.js` route,
so installing-from-URL and printing-to-file always agree.

One script carries both channels — control (eval commands) and feed (raw page
capture). `@match` is the union of the control globs and the feed rules' hosts; the
daemon decides per URL which channel is live (see /config), so adding a feed rule for
a new domain is a rules edit plus a script update, never a hand-edited header.
"""

from __future__ import annotations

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


def build(daemon_url: str, secret, match="*://*/*", feed_hosts=(),
          version: str | None = None) -> str:
    daemon_url = daemon_url.rstrip("/")
    connect_host = daemon_url.split("//", 1)[-1].split("/")[0].split(":")[0]
    # Monotonic version so Violentmonkey always sees a served script as "newer"
    # and offers to update — the whole point of serving it over a URL.
    version = version or f"0.2.{int(time.time())}"
    cfg_js = json.dumps({"daemon": daemon_url, "secret": secret, "scope": "*"})
    # `match` may be a single glob or a list — emit one @match line per entry.
    matches = list(match) if isinstance(match, (list, tuple)) else [match]
    matches += [m for m in feed_matches(feed_hosts) if m not in matches]
    match_lines = "\n".join(f"// @match        {m}" for m in matches)
    url = install_url(daemon_url, secret)
    header = f"""// ==UserScript==
// @name         tether
// @namespace    tether
// @version      {version}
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
    return header + f"\nwindow.__PUPPET_CFG = {cfg_js};\n\n" + CORE.read_text()
