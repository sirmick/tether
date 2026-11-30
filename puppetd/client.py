"""Thin blocking HTTP client used by the CLI (and the dev harness).

Each call is one synchronous request to the local daemon.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import config


class DaemonDown(Exception):
    pass


class HTTPError(Exception):
    """The daemon answered, with an error (4xx/5xx) — message is its `error` field."""


def _req(method: str, path: str, payload=None, timeout: float = 35):
    cfg = config.require()
    # The CLI is local to the daemon; a 0.0.0.0 bind is reachable via loopback.
    host = cfg["host"]
    if host in ("0.0.0.0", "", "::"):
        host = "127.0.0.1"
    url = f"http://{host}:{cfg['port']}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-Puppet-Secret", cfg["secret"])
    req.add_header("X-Puppet-Client", "cli")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read() or b"{}").get("error")
        except ValueError:
            msg = None
        raise HTTPError(msg or f"HTTP {e.code}")
    except urllib.error.URLError as e:
        raise DaemonDown(
            f"cannot reach puppet daemon at {cfg['host']}:{cfg['port']} ({e}). "
            "Start it with: puppet daemon"
        )


def js(code: str, timeout: float = 30):
    # Client wait must outlast the daemon-side command timeout.
    return _req("POST", "/js", {"code": code, "timeout": timeout}, timeout=timeout + 5)


def status():
    return _req("GET", "/status")


def pin(tabid: str | None = None):
    """Claim one tab for this session, or release with None.

    Worth doing at the start of any long run: with several tabs open the daemon has to
    guess which one you mean, and a guess that changes mid-run reads the wrong page.
    """
    from urllib.parse import quote
    return _req("GET", f"/pin?tab={quote(tabid or '')}")


def history_last():
    return _req("GET", "/history/last")


def history_list():
    r = _req("GET", "/history/list")
    return (r or {}).get("history", [])


def history_get(cid: int):
    return _req("GET", f"/history/get?id={cid}")


def feed_recent(n: int = 20):
    r = _req("GET", f"/feed/recent?n={int(n)}")
    return (r or {}).get("captures", [])


def events(since: int = 0, n: int = 200, kinds: str = ""):
    from urllib.parse import quote
    return _req("GET", f"/events?since={int(since)}&n={int(n)}&kind={quote(kinds)}")


def navigate(url: str, timeout: float = 30):
    return _req("POST", "/navigate", {"url": url, "timeout": timeout}, timeout=timeout + 5)
