"""MCP (Model Context Protocol) over the daemon: tools for an LLM to drive the browser
and read the feed.

Transport is MCP "streamable HTTP" in its simplest legal form: the client POSTs a
JSON-RPC message to ``/mcp`` and gets a single JSON response back (no SSE stream, no
session id). Auth is the daemon's one secret, as ``X-Puppet-Secret`` or
``Authorization: Bearer``. Register with Claude Code:

    claude mcp add --transport http tether http://HOST:8787/mcp \\
        --header "X-Puppet-Secret: SECRET"

``INSTRUCTIONS`` is sent to the client on initialize — it is how the model learns the
rules of the road (one active tab, navigation, pinning, the human in the loop) — and
is also served at ``GET /info`` for callers that do not speak MCP.
"""

from __future__ import annotations

import json

from .events import preview
from .feed import html_to_text

SERVER_VERSION = "0.4.0"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = """\
tether drives a REAL browser tab that a human is logged into, through a userscript, and
keeps a feed of raw pages the human browses. Anti-bot systems see a person, because it
is one. Treat the session with the care you would a colleague's open laptop.

How control works
- Exactly one tab receives commands: the pinned tab if any, else the tab you have been
  driving, else the one most recently in the foreground. `browser_status` shows which.
  With several tabs open, call `browser_pin` before a multi-step task.
- Only sites on the control list can be driven; feed-only sites are captured, never
  driven. A tab on an uncovered site is invisible (status gives a hint).
- `browser_navigate` loads a URL and returns only once the new page has attached,
  reporting where it actually landed (follow redirects from that, not your input).
- A click that triggers navigation is fine: the session follows the page. Afterwards
  call `browser_wait_for` or `browser_snapshot` rather than assuming the new page.
- Pages render asynchronously. Wait for a selector before reading; don't sleep-guess.
- `browser_eval` runs JavaScript in the page (async; `return` a JSON value; `waitFor(sel)`
  is available). Prefer reading the page's own data (framework stores, JSON-LD, its
  fetch endpoints with `await fetch(...)`) over scraping markup. Never return DOM nodes.
- Start with `browser_snapshot` to see a page: text, links, and form controls with
  selectors usable by `browser_click` / `browser_fill`.

The human in the loop
- Logins, CAPTCHAs, 2FA and bot walls are the human's job. If you hit one, stop and say
  so plainly; do not try to solve or bypass it. Resume when they tell you.
- Don't submit purchases, messages, posts or anything irreversible unless asked to.
- Pace yourself like a person would. Hammering a site gets the human's account blocked.
- If tether is paused (status says so), the human switched it off on purpose. Don't try to work
  around it; say so and wait to be told to resume.

The feed
- Pages matching feed rules are saved as raw HTML as the human browses (no automation).
  `feed_recent` lists captures; `feed_read` returns one as readable text.
- `feed_rules_get` / `feed_rules_set` edit which sites and terms are captured.

The pipeline (you are the worker)
- Feed captures flow into a ledger of stages declared in pipeline.json. The daemon runs
  no models: you pull work with `pipeline_claim`, do what the item's `instructions` say
  with its `content` (and `upstream` output, if the stage follows another), and return
  JSON matching its `schema` with `pipeline_submit`. A schema mismatch is rejected but
  your lease stays valid — fix it and resubmit. If an item can't be done, submit `error`.
- `disposition` is the mark for a capture (e.g. listing / irrelevant); later stages can
  select on it. Leases expire (default 5 min) and the item returns to the queue.
- `pipeline_status` shows counts per stage; `pipeline_outputs` reads results with a
  cursor; `pipeline_replay` resets items so they are processed again; editing a stage's
  instructions or schema with `pipeline_stages_set` re-queues everything for it.

Diagnosis: `events` is the daemon's log (clients, commands, navigations, captures,
timeouts). Read it before guessing why something didn't happen.
"""


def _schema(props: dict, required=()):
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": False}


TOOLS = [
    {"name": "browser_status",
     "description": "Connected tabs, which one receives commands (active/pinned), their URLs "
                    "and script versions. Call first.",
     "inputSchema": _schema({})},
    {"name": "browser_navigate",
     "description": "Load a URL in the active tab and wait until the new page has attached. "
                    "Returns the URL it actually landed on, its title and the tab id.",
     "inputSchema": _schema({"url": {"type": "string"},
                             "wait_for": {"type": "string", "description": "CSS selector to wait for after load"},
                             "timeout": {"type": "number", "default": 30}}, ["url"])},
    {"name": "browser_snapshot",
     "description": "Readable view of the current page: title, URL, visible text (truncated), "
                    "links, and form controls/buttons with CSS selectors for click/fill.",
     "inputSchema": _schema({"selector": {"type": "string", "description": "limit to this element"},
                             "max_chars": {"type": "integer", "default": 12000},
                             "max_links": {"type": "integer", "default": 60}})},
    {"name": "browser_eval",
     "description": "Run JavaScript in the page as the body of an async function and return its "
                    "JSON result. `await` and `waitFor(selector, ms)` work. Return data, not DOM nodes.",
     "inputSchema": _schema({"code": {"type": "string"},
                             "timeout": {"type": "number", "default": 30}}, ["code"])},
    {"name": "browser_click",
     "description": "Click the first element matching a CSS selector. If it navigates, the session "
                    "follows; then use browser_wait_for or browser_snapshot.",
     "inputSchema": _schema({"selector": {"type": "string"}}, ["selector"])},
    {"name": "browser_fill",
     "description": "Set an input/textarea/select value and fire input+change events.",
     "inputSchema": _schema({"selector": {"type": "string"}, "value": {"type": "string"}},
                            ["selector", "value"])},
    {"name": "browser_wait_for",
     "description": "Wait until a CSS selector is present; returns its text (truncated).",
     "inputSchema": _schema({"selector": {"type": "string"},
                             "timeout": {"type": "number", "default": 15}}, ["selector"])},
    {"name": "browser_pin",
     "description": "Pin the tab that receives commands (default: the current active tab), or "
                    "release the pin.",
     "inputSchema": _schema({"tab": {"type": "string"}, "release": {"type": "boolean"}})},
    {"name": "browser_history",
     "description": "Recent pages the driven tab landed on (URL, title, time) — the control "
                    "channel's page timeline.",
     "inputSchema": _schema({"n": {"type": "integer", "default": 20}})},
    {"name": "feed_recent",
     "description": "Latest pages saved by the passive feed (site, URL, time, file).",
     "inputSchema": _schema({"n": {"type": "integer", "default": 20},
                             "site": {"type": "string"}})},
    {"name": "feed_read",
     "description": "One feed capture as readable text (scripts/styles stripped), by its `file`.",
     "inputSchema": _schema({"file": {"type": "string"},
                             "max_chars": {"type": "integer", "default": 20000},
                             "raw": {"type": "boolean", "description": "return HTML instead of text"}},
                            ["file"])},
    {"name": "feed_rules_get",
     "description": "The feed rules: which sites/paths/terms are captured, and timings.",
     "inputSchema": _schema({})},
    {"name": "feed_rules_set",
     "description": "Replace the feed rules (full JSON object, as returned by feed_rules_get). "
                    "Takes effect in open tabs within ~20s; a new domain also needs a script update.",
     "inputSchema": _schema({"rules": {"type": "object"}}, ["rules"])},
    {"name": "pipeline_status",
     "description": "Stages with their version and counts: eligible, pending, leased, done, failed, "
                    "and done-by-disposition.",
     "inputSchema": _schema({})},
    {"name": "pipeline_claim",
     "description": "Lease up to n work items (from `stage`, or the first stage with work). Each has "
                    "token, instructions, schema, capture metadata, content, and upstream output. "
                    "`wait` long-polls up to 60s for new work.",
     "inputSchema": _schema({"stage": {"type": "string"}, "n": {"type": "integer", "default": 1},
                             "wait": {"type": "number", "default": 0}})},
    {"name": "pipeline_submit",
     "description": "Complete a leased item: `output` (JSON matching the stage schema) and optional "
                    "`disposition`; or `error` if it cannot be done.",
     "inputSchema": _schema({"token": {"type": "string"}, "output": {},
                             "disposition": {"type": "string"}, "error": {"type": "string"}},
                            ["token"])},
    {"name": "pipeline_replay",
     "description": "Reset items of a stage so they are processed again. Filters: site, since/until "
                    "(ISO capture time), disposition, states (default done+failed), capture id prefixes.",
     "inputSchema": _schema({"stage": {"type": "string"}, "site": {"type": "string"},
                             "since": {"type": "string"}, "until": {"type": "string"},
                             "disposition": {"type": "string"},
                             "states": {"type": "array", "items": {"type": "string"}},
                             "captures": {"type": "array", "items": {"type": "string"}}}, ["stage"])},
    {"name": "pipeline_outputs",
     "description": "Completed results of a stage in completion order; pass the returned `cursor` "
                    "as `since` to read only newer ones.",
     "inputSchema": _schema({"stage": {"type": "string"}, "since": {"type": "integer", "default": 0},
                             "n": {"type": "integer", "default": 50},
                             "disposition": {"type": "string"}}, ["stage"])},
    {"name": "pipeline_stages_get",
     "description": "The stage definitions (pipeline.json) with their computed versions.",
     "inputSchema": _schema({})},
    {"name": "pipeline_stages_set",
     "description": "Replace the stage definitions: {stages: [{name, site?, urlRegex?, after?, "
                    "afterDisposition?, input: text|html|none, maxChars?, instructions, schema?, "
                    "dispositionFrom?, leaseSec?, maxAttempts?, retryDelaySec?, version?}]}.",
     "inputSchema": _schema({"stages": {"type": "array", "items": {"type": "object"}}}, ["stages"])},
    {"name": "events",
     "description": "The daemon's event log, oldest first. Filter by kind prefixes "
                    "(client, cmd, navigate, session, history, feed, pin, auth).",
     "inputSchema": _schema({"since": {"type": "integer", "default": 0},
                             "n": {"type": "integer", "default": 50},
                             "kinds": {"type": "array", "items": {"type": "string"}}})},
]

SNAPSHOT_JS = r"""
const root = SEL ? document.querySelector(SEL) : document.body;
if (!root) throw new Error('no element: ' + SEL);
const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
const q = (v) => '"' + String(v).replace(/"/g, '\\"') + '"';
const unique = (s) => { try { return document.querySelectorAll(s).length === 1; } catch (e) { return false; } };
function selectorFor(el) {
  if (el.id && unique('#' + CSS.escape(el.id))) return '#' + CSS.escape(el.id);
  for (const a of ['name', 'aria-label', 'data-testid', 'placeholder']) {
    const v = el.getAttribute(a);
    if (v) { const s = el.tagName.toLowerCase() + '[' + a + '=' + q(v) + ']'; if (unique(s)) return s; }
  }
  const path = [];
  for (let p = el; p && p !== document.documentElement; p = p.parentElement) {
    if (p.id && unique('#' + CSS.escape(p.id))) { path.unshift('#' + CSS.escape(p.id)); break; }
    const sib = p.parentElement ? [...p.parentElement.children].filter((c) => c.tagName === p.tagName) : [];
    path.unshift(p.tagName.toLowerCase() + (sib.length > 1 ? ':nth-of-type(' + (sib.indexOf(p) + 1) + ')' : ''));
  }
  return path.join(' > ');
}
const label = (e) => ((e.labels && e.labels[0] && e.labels[0].innerText) || e.getAttribute('aria-label')
  || e.placeholder || e.innerText || e.value || '').trim().replace(/\s+/g, ' ').slice(0, 60);
let text = (root.innerText || '').replace(/\n{3,}/g, '\n\n').trim();
const total = text.length;
if (total > MAX) text = text.slice(0, MAX) + '\n… (' + total + ' chars total; pass selector to narrow)';
const links = [...root.querySelectorAll('a[href]')].filter(vis).slice(0, LINKS)
  .map((a) => ({ text: (a.innerText || a.title || '').trim().replace(/\s+/g, ' ').slice(0, 80), href: a.href }));
const controls = [...root.querySelectorAll('input:not([type=hidden]),select,textarea,button,[role=button]')]
  .filter(vis).slice(0, 80).map((e) => ({
    tag: e.tagName.toLowerCase(), type: e.type || undefined, label: label(e),
    value: e.type === 'password' ? undefined : (e.value ? String(e.value).slice(0, 60) : undefined),
    selector: selectorFor(e) }));
return { url: location.href, title: document.title, text, links, controls };
"""


class Tools:
    def __init__(self, store, feed, pipeline=None, by: str = "mcp"):
        self.store, self.feed, self.pipeline, self.by = store, feed, pipeline, by

    def _js(self, code: str, timeout: float = 30):
        r = self.store.enqueue(code, timeout, by=self.by)
        if not r.get("ok"):
            raise ToolError(r.get("error") or "failed")
        return r.get("value")

    # -- browser
    def browser_status(self):
        from . import config as _cfg
        st = self.store.status()
        return {k: st.get(k) for k in ("connected", "url", "active_tab", "pinned", "tab_detail", "hint")
                if st.get(k) is not None} | {"clients": self.store.clients(), "paused": _cfg.paused()}

    def browser_navigate(self, url, wait_for=None, timeout=30):
        r = self.store.navigate(url, float(timeout), by=self.by)
        if not r.get("ok"):
            raise ToolError(r.get("error"))
        if wait_for:
            self._js(f"return !!(await waitFor({json.dumps(wait_for)}, {int(float(timeout) * 1000)}));",
                     float(timeout) + 5)
        return r

    def browser_snapshot(self, selector=None, max_chars=12000, max_links=60):
        code = (f"const SEL = {json.dumps(selector)}; const MAX = {int(max_chars)}; "
                f"const LINKS = {int(max_links)};\n" + SNAPSHOT_JS)
        return self._js(code, 20)

    def browser_eval(self, code, timeout=30):
        return self._js(code, float(timeout))

    def browser_click(self, selector):
        s = json.dumps(selector)
        # Click on the next tick so a navigating click still returns its answer.
        return self._js(f"const el = document.querySelector({s}); if (!el) throw new Error('no element: ' + {s});"
                        "el.scrollIntoView({block: 'center'}); setTimeout(() => el.click(), 0);"
                        "return {clicked: (el.innerText || el.value || el.tagName).trim().slice(0, 80)};", 10)

    def browser_fill(self, selector, value):
        s = json.dumps(selector)
        return self._js(f"const el = document.querySelector({s}); if (!el) throw new Error('no element: ' + {s});"
                        f"el.focus(); el.value = {json.dumps(value)};"
                        "el.dispatchEvent(new Event('input', {bubbles: true}));"
                        "el.dispatchEvent(new Event('change', {bubbles: true})); return true;", 10)

    def browser_wait_for(self, selector, timeout=15):
        return self._js(f"const el = await waitFor({json.dumps(selector)}, {int(float(timeout) * 1000)});"
                        "return (el.innerText || el.value || '').trim().slice(0, 500);", float(timeout) + 5)

    def browser_pin(self, tab=None, release=False):
        if release:
            return self.store.pin(None)
        tab = tab or self.store.status().get("active_tab")
        if not tab:
            raise ToolError("no tab to pin")
        return self.store.pin(tab)

    def browser_history(self, n=20):
        return [{k: e.get(k) for k in ("id", "ts", "url", "title", "tabid")}
                for e in self.store.history_list(int(n))]

    # -- feed
    def feed_recent(self, n=20, site=None):
        items = self.feed.recent(500 if site else int(n))
        if site:
            items = [e for e in items if e.get("site") == site][-int(n):]
        return [{k: e.get(k) for k in ("capturedAt", "site", "url", "title", "file", "bytes", "trigger")}
                for e in items]

    def feed_read(self, file, max_chars=20000, raw=False):
        try:
            html, meta = self.feed.read(file)
        except FileNotFoundError:
            raise ToolError(f"no such capture: {file}")
        body = html if raw else html_to_text(html)
        total = len(body)
        if total > max_chars:
            body = body[:max_chars] + f"\n… ({total} chars total)"
        return {"url": meta.get("url"), "title": meta.get("title"),
                "capturedAt": meta.get("capturedAt"), "chars": total, "content": body}

    def feed_rules_get(self):
        return self.feed.rules()

    def feed_rules_set(self, rules):
        if not isinstance(rules, dict) or not isinstance(rules.get("sites", []), list):
            raise ToolError("rules must be an object with a 'sites' list")
        for r in rules.get("sites", []):
            if not isinstance(r, dict) or not r.get("name") or not r.get("hostSuffix"):
                raise ToolError("every site rule needs at least 'name' and 'hostSuffix'")
        tmp = self.feed.rules_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rules, indent=2) + "\n")
        tmp.replace(self.feed.rules_path)
        self.store.events.emit("feed.rules", by=self.by, sites=len(rules.get("sites", [])))
        return {"ok": True, "sites": [r["name"] for r in rules.get("sites", [])]}

    # -- pipeline
    def _pl(self, fn, *a, **kw):
        from .pipeline import PipelineError
        try:
            return fn(*a, **kw)
        except PipelineError as e:
            raise ToolError(str(e))

    def pipeline_status(self):
        return self._pl(self.pipeline.status)

    def pipeline_claim(self, stage=None, n=1, wait=0):
        return self._pl(self.pipeline.claim, stage, n, self.by, float(wait))

    def pipeline_submit(self, token, output=None, disposition=None, error=None):
        return self._pl(self.pipeline.submit, token, output, disposition, error)

    def pipeline_replay(self, stage, **filters):
        return self._pl(self.pipeline.replay, stage, **filters)

    def pipeline_outputs(self, stage, since=0, n=50, disposition=None):
        return self._pl(self.pipeline.outputs, stage, since, n, disposition)

    def pipeline_stages_get(self):
        return self._pl(self.pipeline.stages)

    def pipeline_stages_set(self, stages):
        return self._pl(self.pipeline.set_stages, {"stages": stages})

    def events(self, since=0, n=50, kinds=None):
        return self.store.events.since(int(since), int(n), kinds or None)


class ToolError(Exception):
    pass


def _result(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def handle_message(msg: dict, tools: Tools) -> dict | None:
    """One JSON-RPC message in, one response out (None for notifications)."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    id_, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if id_ is None:  # notification (initialized, cancelled, ...): nothing to say
        return None
    if method == "initialize":
        want = params.get("protocolVersion")
        return _result(id_, {
            "protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "tether", "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        fn = getattr(tools, name, None) if any(t["name"] == name for t in TOOLS) else None
        if fn is None:
            return _error(id_, -32602, f"unknown tool: {name}")
        try:
            value = fn(**args)
        except ToolError as e:
            return _result(id_, {"content": [{"type": "text", "text": str(e)}], "isError": True})
        except TypeError as e:
            return _result(id_, {"content": [{"type": "text", "text": f"bad arguments: {e}"}],
                                 "isError": True})
        except Exception as e:  # a tool must never take the daemon down
            return _result(id_, {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}],
                                 "isError": True})
        text = value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False,
                                                               default=str)
        tools.store.events.emit("mcp.call", tool=name, args=preview(args, 200))
        return _result(id_, {"content": [{"type": "text", "text": text}], "isError": False})
    return _error(id_, -32601, f"method not found: {method}")


def handle(body: bytes, tools: Tools) -> tuple[int, object | None]:
    """HTTP POST /mcp body -> (status, json or None). Supports JSON-RPC batches."""
    try:
        msg = json.loads(body or b"null")
    except ValueError:
        return 400, _error(None, -32700, "parse error")
    if isinstance(msg, list):
        out = [r for r in (handle_message(m, tools) for m in msg) if r is not None]
        return (200, out) if out else (202, None)
    r = handle_message(msg, tools)
    return (200, r) if r is not None else (202, None)


def info_markdown() -> str:
    lines = ["# tether — how to drive it", "", INSTRUCTIONS, "## Tools (MCP at POST /mcp)", ""]
    for t in TOOLS:
        args = ", ".join(t["inputSchema"]["properties"]) or "—"
        lines.append(f"- **{t['name']}**({args}) — {t['description']}")
    lines += ["", "Without MCP, the same operations are plain HTTP: POST /js {code}, POST /navigate {url},",
              "GET /status, GET /events?since=N, GET /feed/recent — all with header X-Puppet-Secret."]
    return "\n".join(lines) + "\n"
