"""The daemon's state: a capture history timeline + a command queue.

This is the rendezvous between two blocking clients:

  - the CLI calls ``enqueue()`` and blocks until the browser posts a result
    (or it times out — it never hangs forever);
  - the userscript calls ``poll()`` (long-poll) to pick up the next command,
    runs it, and calls ``put_result()``.

A single ``threading.Condition`` coordinates both sides.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from .events import EventLog, preview

# A browser is considered "connected" if it has polled/captured within this window.
LIVENESS_WINDOW = 35.0

# How long the tab that is CURRENTLY being driven keeps the session after its heartbeat
# lapses. A navigation unloads the page, so the driven tab stops polling for a few seconds
# — and without this the session was handed to whichever OTHER tab the human last looked
# at, so every subsequent read returned the wrong page. That failure silently killed
# 5 of 6 searches in a real run with four tabs open. Commands simply wait here instead;
# the blocked caller already has its own timeout.
SESSION_GRACE = 25.0

# A tab counts as "live right now" (vs merely inside LIVENESS_WINDOW) if it has been heard
# from this recently. Reported separately so a caller can tell a real second tab from a
# stale id still ageing out of the 35s window.
FRESH_WINDOW = 10.0

# A script instance not heard from for this long is reported gone. Every instance
# re-checks /config at least every 20s (control tabs also long-poll), so this is
# ~2 missed beats — a navigation's brief silence never trips it.
GONE_AFTER = 45.0


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.hist_dir = self.root / "history"
        self.hist_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.hist_dir / "index.json"

        self._cond = threading.Condition()
        self._queue: list[dict] = []        # commands waiting for userscript pickup
        self._inflight: dict[str, dict] = {}  # id -> command picked up, awaiting result
        self._results: dict[str, dict] = {}   # id -> result posted by browser
        self._history: list[dict] = self._load_index()
        self._last_seen: float = 0.0           # last time any browser talked to us
        self._status: dict = {}                # last known {url, tab, title}
        self._tabs: dict[str, dict] = {}       # tabid -> {visible_ts, last_seen, url, last_cmd}
        self._pinned: str | None = None        # tab explicitly claimed by a caller
        # Every script instance that has talked to us, control or feed-only, with the
        # script version it runs — for the status page. Not used for routing: feed-only
        # tabs never poll, so letting them into _tabs would make them "active" and
        # strand commands.
        self._clients: dict[str, dict] = {}
        self._meta: dict[str, dict] = {}       # cmd id -> {by, t0, tab} while a caller waits
        self.events = EventLog(self.root)

    # ----------------------------------------------------------------- history
    def _load_index(self) -> list[dict]:
        if self.index_path.exists():
            try:
                return json.loads(self.index_path.read_text())
            except Exception:
                return []
        return []

    def _save_index(self) -> None:
        self.index_path.write_text(json.dumps(self._history, indent=2))

    def add_capture(self, url, ts, tab, html, title=None, tabid=None, visible=False):
        with self._cond:
            now = time.time()
            if tabid:
                self._note_tab(tabid, visible, url, now)
                active = self._active_tab(now)
                if active is not None and tabid != active:
                    self._last_seen = now
                    return None  # ignore captures from non-active tabs
            cid = len(self._history) + 1
            fname = f"cap-{cid:04d}.html"
            (self.hist_dir / fname).write_text(html or "", encoding="utf-8")
            entry = {
                "id": cid,
                "tabid": tabid,
                "url": url,
                "ts": ts,
                "tab": tab,
                "title": title,
                "file": str(self.hist_dir / fname),
                "bytes": len(html or ""),
            }
            self._history.append(entry)
            self._save_index()
            self.events.emit("history.capture", tab=tabid, id=cid, url=url, title=title,
                             bytes=entry["bytes"])
            self._cond.notify_all()  # navigate() waits on the landing capture
            self._status = {"url": url, "tab": tab, "title": title, "ts": ts}
            self._last_seen = time.time()
            return entry

    def history_last(self) -> dict | None:
        with self._cond:
            return dict(self._history[-1]) if self._history else None

    def history_list(self, limit: int = 50) -> list[dict]:
        with self._cond:
            return [dict(e) for e in self._history[-limit:]]

    def history_get(self, cid: int) -> dict | None:
        with self._cond:
            for e in self._history:
                if e["id"] == cid:
                    return dict(e)
            return None

    def purge(self, keep, apply: bool = False) -> dict:
        """Forget everything recorded from pages that are no longer in scope.

        keep(url) -> bool says whether a URL is still allowed. History captures (and their
        HTML files), events that carry a URL, and client records are dropped when it is not.
        Without apply, only reports what would go.
        """
        from urllib.parse import urlsplit

        def host(u):
            try:
                return urlsplit(u).hostname or "?"
            except ValueError:
                return "?"

        with self._cond:
            hist = [e for e in self._history if e.get("url") and not keep(e["url"])]
            clients = [t for t, c in self._clients.items() if c.get("url") and not keep(c["url"])]
            drop_ev = lambda e: bool(e.get("url")) and not keep(e["url"])  # noqa: E731
            n_events = self.events.purge(drop_ev, apply=apply)
            hosts = sorted({host(e["url"]) for e in hist}
                           | {host(self._clients[t]["url"]) for t in clients})
            if apply:
                for e in hist:
                    Path(e["file"]).unlink(missing_ok=True)
                gone = {e["id"] for e in hist}
                self._history = [e for e in self._history if e["id"] not in gone]
                self._save_index()
                for t in clients:
                    del self._clients[t]
                if self._status.get("url") and not keep(self._status["url"]):
                    self._status = {}
        return {"applied": apply, "history": len(hist), "events": n_events,
                "clients": len(clients), "hosts": hosts}

    # ------------------------------------------------------------- tab tracking
    def _note_tab(self, tabid, visible, url, now):
        t = self._tabs.get(tabid)
        if t is None:
            t = {"visible_ts": 0.0, "last_seen": 0.0, "url": None, "last_cmd": 0.0,
                 "first_seen": now}
            self._tabs[tabid] = t
        t["last_seen"] = now
        if url:
            t["url"] = url
        if visible:
            t["visible_ts"] = now

    def _handoff(self, old, new, now, why):
        """Move the driving session from a page that unloaded to its successor.

        A navigation replaces the script instance (new tab id). Without this the
        session stays with the dead id until it ages out — or worse, fails over to
        some other tab — and the next read hits the wrong page.
        """
        o = self._tabs.get(old)
        if o is None or new == old:
            return False
        n = self._tabs.setdefault(new, {"visible_ts": 0.0, "last_seen": now, "url": None,
                                        "last_cmd": 0.0, "first_seen": now})
        moved = []
        if self._pinned == old:
            self._pinned = new
            moved.append("pin")
        driven = max(self._tabs.items(), key=lambda kv: kv[1]["last_cmd"])[0]
        if driven == old and o["last_cmd"] > 0:
            n["last_cmd"] = max(n["last_cmd"], now)
            moved.append("session")
        if not moved:
            return False
        n["visible_ts"] = max(n["visible_ts"], o["visible_ts"])
        o["last_cmd"] = 0.0
        o["last_seen"] = 0.0          # retire it: it will never poll again
        if old in self._clients:
            self._clients[old]["gone"] = True
        self.events.emit("session.handoff", tab=new, prev=old, moved=",".join(moved), why=why)
        self._cond.notify_all()
        return True

    def note_client(self, tabid, url, ver, control, prev=None):
        if not tabid:
            return
        with self._cond:
            if control and prev and tabid not in self._tabs and prev in self._tabs:
                self._handoff(prev, tabid, time.time(), "page reported its predecessor")
            prev = self._clients.get(tabid)
            self._clients[tabid] = {"url": url, "ver": ver, "control": bool(control),
                                    "last_seen": time.time(), "gone": False,
                                    "first_seen": prev["first_seen"] if prev else time.time()}
            if prev is None or prev.get("gone"):
                self.events.emit("client.connect", tab=tabid, url=url, ver=ver,
                                 control=bool(control))
            elif url and prev.get("url") != url:
                self.events.emit("client.navigate", tab=tabid, url=url, control=bool(control))
            # Bounded: a long session sees a new id per page load.
            if len(self._clients) > 200:
                for tid in sorted(self._clients, key=lambda t: self._clients[t]["last_seen"])[:50]:
                    del self._clients[tid]

    def reap(self) -> None:
        """Report script instances that went quiet (closed tab, navigated away, sleep)."""
        with self._cond:
            now = time.time()
            for tid, c in self._clients.items():
                if not c.get("gone") and now - c["last_seen"] > GONE_AFTER:
                    c["gone"] = True
                    self.events.emit("client.gone", tab=tid, url=c.get("url"),
                                     after=round(now - c["first_seen"]))
                    if self._pinned == tid:
                        self.events.emit("pin.stale", tab=tid)

    def clients(self, window: float = 600.0) -> list[dict]:
        with self._cond:
            now = time.time()
            return [{"tab": tid, **c, "age": round(now - c["last_seen"], 1)}
                    for tid, c in sorted(self._clients.items(),
                                         key=lambda kv: -kv[1]["last_seen"])
                    if now - c["last_seen"] < window]

    def _active_tab(self, now):
        """The single tab that should receive commands.

        Order of precedence:
          1. an explicitly pinned tab, while it is live or inside SESSION_GRACE;
          2. the tab currently being driven — the one that most recently ran a command —
             on the same terms. This is what stops a navigation (which unloads the page
             and briefly stops its heartbeat) from handing the session to another tab;
          3. one live tab → it, even if the browser is backgrounded;
          4. several → the one most recently in the foreground.

        Returning a tab that is inside its grace but not currently polling is deliberate:
        commands queue until it re-attaches rather than executing against the wrong page.
        Old-code pollers send no tab id, so they never qualify.
        """
        def usable(tid):
            t = self._tabs.get(tid)
            if not t:
                return False
            age = now - t["last_seen"]
            if age < LIVENESS_WINDOW:
                return True
            # inside the grace window, and it was genuinely the one being driven
            return t["last_cmd"] > 0 and (now - t["last_cmd"]) < SESSION_GRACE

        if self._pinned and usable(self._pinned):
            return self._pinned

        driven = max((t["last_cmd"], tid) for tid, t in self._tabs.items())[1] \
            if self._tabs else None
        if driven and self._tabs[driven]["last_cmd"] > 0 and usable(driven):
            return driven

        live = {tid: t for tid, t in self._tabs.items()
                if now - t["last_seen"] < LIVENESS_WINDOW}
        if not live:
            return None
        if len(live) == 1:
            return next(iter(live))
        visible = {tid: t for tid, t in live.items() if t["visible_ts"] > 0} or live
        return max(visible.items(), key=lambda kv: kv[1]["visible_ts"])[0]

    # ------------------------------------------------------------------ pinning
    def pin(self, tabid: str | None) -> dict:
        """Claim one tab for this session (or clear the claim with None).

        With several tabs open the daemon otherwise has to guess which one the caller
        means; a long crawl should pin the tab it is driving and stop guessing.
        """
        with self._cond:
            self._pinned = tabid or None
            self._cond.notify_all()
            self.events.emit("pin", tab=self._pinned)
            return {"pinned": self._pinned,
                    "known": self._pinned in self._tabs if self._pinned else None}

    # --------------------------------------------------------------- liveness
    def status(self, match_globs: list[str] | None = None) -> dict:
        """Liveness plus enough detail to diagnose the usual failures without guessing.

        `tabs` counts everything inside LIVENESS_WINDOW, which includes stale ids still
        ageing out — so a caller polling this to "wait for one tab" sees phantom tabs for
        up to 35s. `tabs_fresh` counts only tabs heard from in the last FRESH_WINDOW,
        which is what you actually want. `tab_detail` makes the difference visible.

        When nothing is connected, `hint` says whether the last known URL was outside the
        userscript's @match list — an unscoped domain is otherwise indistinguishable from
        a dead browser, and that costs real diagnosis time.
        """
        with self._cond:
            now = time.time()
            active = self._active_tab(now)
            connected = self._last_seen > 0 and (now - self._last_seen) < LIVENESS_WINDOW
            url = self._tabs[active]["url"] if active in self._tabs else self._status.get("url")
            detail = [
                {"tab": tid,
                 "url": t["url"],
                 "age": round(now - t["last_seen"], 1),
                 "fresh": (now - t["last_seen"]) < FRESH_WINDOW,
                 "driving": t["last_cmd"] > 0 and (now - t["last_cmd"]) < SESSION_GRACE}
                for tid, t in sorted(self._tabs.items(),
                                     key=lambda kv: -kv[1]["last_seen"])
                if now - t["last_seen"] < LIVENESS_WINDOW
            ]
            out = {
                "connected": connected,
                "url": url,
                "active_tab": active,
                "pinned": self._pinned,
                "tabs": len(detail),
                "tabs_fresh": sum(1 for d in detail if d["fresh"]),
                "tab_detail": detail,
                "captures": len(self._history),
                "pending": len(self._queue) + len(self._inflight),
                "last_seen": self._last_seen,
            }
            if not detail:
                hint = self._scope_hint(self._status.get("url"), match_globs)
                if hint:
                    out["hint"] = hint
            return out

    @staticmethod
    def _scope_hint(url: str | None, match_globs: list[str] | None) -> str | None:
        """'No tab' on a domain the userscript does not @match looks exactly like a dead
        browser. It isn't — the script simply never injected. Say so."""
        if not url or not match_globs:
            return None
        import fnmatch
        if any(fnmatch.fnmatch(url, g) for g in match_globs):
            return None
        host = url.split("/")[2] if "://" in url else url
        return (f"no tab connected, and the last known URL ({host}) is not in the "
                f"userscript @match list — the script never injected there. Add the "
                f"domain to ~/.puppet/config.json 'match' and force-update the script.")

    # ----------------------------------------------------------- command flow
    def enqueue(self, code: str, timeout: float, by: str | None = None) -> dict:
        """CLI side: queue code for the browser and block for the result.

        `by` names the caller (cli, ui, mcp, a script) for the event log.
        """
        cid = uuid.uuid4().hex
        with self._cond:
            self._queue.append({"id": cid, "code": code})
            self._meta[cid] = {"by": by or "api", "t0": time.time(), "tab": None}
            self.events.emit("cmd.queued", cmd=cid[:8], by=by or "api", code=preview(code, 500))
            self._cond.notify_all()
            deadline = time.time() + timeout
            try:
                while cid not in self._results:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        # Give up; drop the command if still queued/in-flight.
                        picked = cid in self._inflight
                        self._queue = [c for c in self._queue if c["id"] != cid]
                        self._inflight.pop(cid, None)
                        self.events.emit("cmd.timeout", cmd=cid[:8], tab=self._meta[cid]["tab"],
                                         by=by or "api", after=timeout,
                                         stage="running" if picked else "no tab picked it up")
                        return {
                            "ok": False,
                            "error": "timeout: no puppet tab responding",
                        }
                    self._cond.wait(remaining)
                res = self._results.pop(cid)
                m = self._meta[cid]
                self.events.emit("cmd.done", cmd=cid[:8], tab=m["tab"], by=m["by"],
                                 ok=bool(res.get("ok")),
                                 ms=round((time.time() - m["t0"]) * 1000),
                                 value=preview(res.get("value")) if res.get("ok") else None,
                                 error=None if res.get("ok") else preview(res.get("error")))
                return res
            finally:
                self._meta.pop(cid, None)

    def poll(self, timeout, tabid=None, visible=False, url=None) -> dict | None:
        """Userscript side: long-poll for the next command (or None on timeout).

        Only the active tab is handed commands; every other poller (background
        tabs, lingering old-code instances) parks here and gets nothing.
        """
        with self._cond:
            now = time.time()
            self._last_seen = now
            if tabid:
                self._note_tab(tabid, visible, url, now)
            deadline = now + timeout
            while True:
                now = time.time()
                if self._queue and tabid is not None and tabid == self._active_tab(now):
                    cmd = self._queue.pop(0)
                    self._inflight[cmd["id"]] = cmd
                    self._tabs[tabid]["last_cmd"] = now   # this tab now owns the session
                    if cmd["id"] in self._meta:
                        self._meta[cmd["id"]]["tab"] = tabid
                    return cmd
                remaining = deadline - now
                if remaining <= 0:
                    return None
                # Wake at least every second to re-evaluate which tab is active.
                self._cond.wait(min(remaining, 1.0))

    def navigate(self, url: str, timeout: float = 30, by: str | None = None) -> dict:
        """Navigate the active tab and block until the new page has attached.

        Returns where it actually landed (redirects included) and the tab id now
        holding the session.
        """
        t0 = time.time()
        deadline = t0 + timeout
        with self._cond:
            start = self._active_tab(t0)
            mark = len(self._history)
        if not start:
            return {"ok": False, "error": "no control tab connected"}
        code = f"setTimeout(() => {{ location.href = {json.dumps(url)}; }}, 50); return true;"
        r = self.enqueue(code, min(10.0, timeout), by=by)
        if not r.get("ok"):
            return r
        self.events.emit("navigate", tab=start, url=url, by=by or "api")
        target = url.split("#")[0]
        with self._cond:
            while True:
                now = time.time()
                act = self._active_tab(now)
                fresh = [e for e in self._history[mark:] if e.get("tabid") == act]
                if act and act != start and fresh:
                    e = fresh[-1]
                    return {"ok": True, "tab": act, "url": e["url"], "title": e.get("title"),
                            "ms": round((now - t0) * 1000)}
                # Hash-only change: same document, same script instance.
                if act == start and fresh and fresh[-1]["url"] == url and "#" in url                         and fresh[-1]["url"].split("#")[0] == target:
                    return {"ok": True, "tab": act, "url": url, "title": fresh[-1].get("title"),
                            "ms": round((now - t0) * 1000)}
                # Fallback when the predecessor note was lost (storage write raced the
                # unload): after a beat, a single brand-new control tab is the successor.
                if act == start and now - t0 > 3:
                    new = [tid for tid, t in self._tabs.items()
                           if t.get("first_seen", 0) > t0 and tid != start]
                    if len(new) == 1:
                        self._handoff(start, new[0], now, "only new tab after navigate")
                        continue
                if now >= deadline:
                    return {"ok": False, "tab": act,
                            "error": f"navigation to {url} did not re-attach within {timeout}s"}
                self._cond.wait(min(0.5, deadline - now))

    def requeue(self, cmd: dict) -> None:
        """Undo a poll() hand-off whose response never reached the browser."""
        with self._cond:
            if self._inflight.pop(cmd["id"], None) is not None:
                self._queue.insert(0, cmd)
                self.events.emit("cmd.requeued", cmd=cmd["id"][:8],
                                 reason="tab went away before receiving it")
                self._cond.notify_all()

    def put_result(self, cid: str, result: dict) -> None:
        """Userscript side: deliver a command's result, waking the blocked CLI."""
        with self._cond:
            self._inflight.pop(cid, None)
            # Only keep results someone is still waiting for; a late answer to a
            # timed-out command would otherwise sit in _results forever.
            if cid in self._meta:
                self._results[cid] = result
            else:
                self.events.emit("cmd.late", cmd=str(cid)[:8], ok=bool(result.get("ok")))
            self._last_seen = time.time()
            self._cond.notify_all()
