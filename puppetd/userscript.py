"""Build the installable GM userscript (header + config + core.js).

Shared by the CLI (`puppet userscript`) and the daemon's `/puppet.user.js` route,
so installing-from-URL and printing-to-file always agree.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / "userscript" / "core.js"


def build(daemon_url: str, secret, match="*://*/*", version: str | None = None) -> str:
    daemon_url = daemon_url.rstrip("/")
    connect_host = daemon_url.split("//", 1)[-1].split("/")[0].split(":")[0]
    # Monotonic version so Violentmonkey always sees a served script as "newer"
    # and offers to update — the whole point of serving it over a URL.
    version = version or f"0.1.{int(time.time())}"
    cfg_js = json.dumps({"daemon": daemon_url, "secret": secret, "scope": "*"})
    # `match` may be a single glob or a list — emit one @match line per entry.
    matches = match if isinstance(match, (list, tuple)) else [match]
    match_lines = "\n".join(f"// @match        {m}" for m in matches)
    header = f"""// ==UserScript==
// @name         puppet
// @namespace    puppet
// @version      {version}
// @description  Bridge a logged-in tab to the puppet daemon
{match_lines}
// @run-at       document-start
// @grant        GM_xmlhttpRequest
// @connect      {connect_host}
// @downloadURL  {daemon_url}/puppet.user.js
// @updateURL    {daemon_url}/puppet.user.js
// ==/UserScript==
"""
    return header + f"\nwindow.__PUPPET_CFG = {cfg_js};\n\n" + CORE.read_text()
