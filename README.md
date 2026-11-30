# tether

A browser userscript bridge to a backend, doing two jobs:

1. **Control** (`puppetd/`, `userscript/core.js`, `bin/puppet`) — automate a real,
   human-logged-in browser session from a CLI/UI. Documented below and in
   [PUPPET.md](./PUPPET.md).
2. **Feed** (`puppetd/feed.py`) — passively ship the raw HTML of pages you browse
   to disk, for offline fact/data extraction. See [FEED.md](./FEED.md).

Both run over **one userscript, one daemon, one secret**:

```
  puppet CLI  ──HTTP──▶  daemon (host)  ◀──HTTP──  userscript (browser tab)
  (the AI/UI)            history + queue           control: evals JS, reports routes
                         + feed store              feed:    ships settled pages
  offline parser ◀── feed files
```

- The daemon decides per URL which channel is live (`GET /config`, re-asked on every SPA route
  change). Control (remote JS eval) runs only on the `match` globs in `~/.puppet/config.json`;
  feed rules can add sites that are captured but **never driven**.
- `@match` in the generated script is the union of both, so a new feed domain needs no hand edits.
- Every request carries `X-Puppet-Secret`. The install URL carries it as `?k=` — the script
  embeds the secret, so it is never served without it. Get the URL from `puppet install`.

## Control: puppet

Drive a **real, human-logged-in browser tab** synchronously from a CLI —
Selenium-for-the-hands, but with no webdriver / Marionette / CDP fingerprint.
Because the tab is a genuine human session, anti-bot defenses (DataDome et al.)
see a human, and the human and AI share the tab: the human handles gated steps
(logins, CAPTCHAs), the AI does the grinding.

The AI **is** the loop — it runs `puppet` commands turn by turn and reads the
output, exactly like any other shell tool. See [PUPPET.md](./PUPPET.md) for the
full design.

- **Userscript** (`userscript/core.js`) — reports `outerHTML`+URL on every load
  and SPA route change; long-polls the daemon for JS to `eval`.
- **Daemon** (`puppetd/`, stdlib-only) — holds the capture timeline and command
  queue; bridges blocking CLI calls to the polling userscript.
- **CLI** (`puppet`) — each call is one blocking request to the daemon.

## Quick start

```bash
# 1. start the daemon (generates ~/.puppet/config.json with a shared secret)
./bin/puppet daemon                       # or: pip install -e . && puppet daemon

# 2. open the status page the daemon prints (http://<host>:8787/?k=<secret>) in the Firefox
#    you browse from: it has setup steps, an Install / update button, live tabs + script
#    versions, feed rules and recent captures. (`puppet install` prints the script URL.)

# 3. open the target site in that Firefox, then drive it:
./bin/puppet status
./bin/puppet js 'return location.href'
./bin/puppet js 'return await fetch("/api/...").then(r=>r.json())'   # the real prize
./bin/puppet history last
```

## Command surface

| command | meaning |
|---|---|
| `puppet js '<code>'` | eval in the active tab, `await` promises, return JSON (the only real verb) |
| `puppet history last \| list \| get <id>` | the capture timeline (big HTML → file) |
| `puppet click/goto/fill/wait` | sugar over `js` |
| `puppet status` | is a tab connected, what URL |
| `puppet feed [N]` | latest feed captures (see [FEED.md](./FEED.md)) |
| `puppet daemon \| init \| install \| userscript` | lifecycle |

**Locked semantics:** reads return through `js`; navigations are observed through
the *next capture* (a click that navigates destroys the userscript mid-call, so
you act, then `history last` to see where you landed). `js` supports `await` and
times out with a clear error — it never hangs. Big payloads → file path.

## Security

The daemon runs arbitrary JS in a logged-in browser, so: it binds to one
interface (default `127.0.0.1`), requires the secret on every request (header, or
`?k=` on the install routes), compares it in constant time, and only enables eval on
the `match` globs — feed-only sites are never driven. Captured HTML carries
session PII — it stays under `~/.puppet/` (or wherever `feed.dir` points). For a LAN browser, set `host` in
`~/.puppet/config.json` to the daemon's LAN IP (never the public interface).

## Development

Fully autonomous, headless dev loop — no real browser, no real target needed:

```bash
pip install playwright && playwright install firefox
python dev/harness.py     # headless Firefox + local fixtures, asserts full round-trips
python tests/test_smoke.py  # browserless daemon/store/client tests
```

`dev/harness.py` injects `core.js` with Playwright's `add_init_script` (the same
hook GM provides) and points it at `dev/fixtures/` — which fake a `pushState` SPA
route change and delayed async content. The only dev/prod difference is a ~5-line
transport shim (`fetch` vs `GM_xmlhttpRequest`), selected by `typeof GM_xmlhttpRequest`.

The one human-in-the-loop moment is once, at the end: install the userscript in
real Firefox and confirm an end-to-end hit on the real target passes its bot wall.
