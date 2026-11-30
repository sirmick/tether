# puppet — design & build plan

A CLI that lets an AI drive a **real, human-logged-in Firefox tab** synchronously —
Selenium-for-the-hands, but with no webdriver / Marionette / CDP fingerprint. Because the
browser is a genuine human session, anti-bot defenses (DataDome et al.) see a human, and the
human and AI can share the same tab: the human handles gated/ambiguous steps (logins,
CAPTCHAs), the AI does the grinding.

> Status: design only. Implement in a dedicated repo (NOT inside a grove space).

## Why this exists

The motivating problem: scraping a DataDome-protected site (CARFAX) failed because every
automation transport advertises itself — geckodriver/Marionette set `navigator.webdriver=true`,
CDP is detectable, even Camoufox couldn't get past a flagged IP. A userscript in normal Firefox
has **none** of those tells; it *is* a human session. That sidesteps the entire bot-detection
arms race, and the cohabitation property (human can take over mid-flow) falls out for free.

## Mental model

The AI does not run an agent loop or watch files. **The AI is the loop**: it runs `puppet`
CLI commands turn by turn and reads the output, exactly like any other shell tool. `puppet` is a
synchronous RPC into a live browser tab.

Two primitives generate everything:
- `puppet js '<code>'` — the universal verb. click = `el.click()`, read = `return outerHTML`,
  fill = `el.value=…`, navigate = `location=…`, extract = `return JSON.parse(...)`.
- `puppet history last` — the observation channel: the capture the userscript pushed on the last
  page load (HTML + `{url, ts, tab}`).

Everything else is sugar over `puppet js`.

## Architecture — three pieces

1. **Userscript** (browser-side; Greasemonkey/Tampermonkey/Violentmonkey, domain-scoped via
   `@match`). On every page load **and** SPA route change, it captures `outerHTML` + URL + meta
   and sends it to the daemon. It also polls the daemon for pending JS, `eval`s it (async/await
   aware, with a timeout), and sends results back.
2. **Daemon** (a server process on the host where the AI runs). Holds the capture **history
   timeline** (file-backed) and a **command queue**, and bridges blocking CLI calls to the
   polling userscript.
3. **`puppet` CLI** (what the AI/human runs). Each invocation is one blocking HTTP call to the
   daemon.

## Topology — daemon lives on the AI's host, not "localhost-to-the-browser"

The daemon is a server with two clients: the `puppet` CLI (AI) and the userscript (browser),
which may be on different machines.

- **Run the daemon on the AI's host.** CLI calls are then truly local (zero latency; the AI makes
  many synchronous calls). The browser reaches the daemon over the LAN.
- `GM_xmlhttpRequest` can hit any host (declare `@connect <daemon-host>` in the userscript
  header), so the browser→daemon hop works directly.
- **No tunnel, no geckodriver.** When browser and daemon share a LAN, the browser dials the
  daemon's LAN IP directly. (If they're not on the same network, tunnel the daemon's port.)
- Generalization: the daemon is the rendezvous, so the browser can be anywhere that can reach it
  — desktop, laptop, phone, or remote via tunnel. The daemon doesn't care where the hands are.

## Command surface

- **Core:** `puppet js '<code>'` — eval in the active tab, await promises, return JSON (or a file
  path for big results).
- **Observe:** `puppet history last | list | get <id>` — the capture timeline; large HTML written
  to a file, printing path + summary (screenshot-style).
- **Sugar (thin wrappers over `js`):** `puppet click <sel>`, `puppet goto <url>`,
  `puppet fill <sel> <val>`, `puppet wait <sel>`.
- **Meta:** `puppet status` — is a tab connected, what URL, what scope.

## Locked semantics

- `puppet js` is the only real verb; the rest is sugar.
- **Reads** return through `puppet js`; **navigations** are observed through the **next capture**.
  A click that navigates destroys the userscript mid-call, so its result never returns — you act,
  then `puppet history last` to see where you landed. The capture stream is the source of truth
  for "what happened"; `js` return values are a bonus for synchronous reads.
- `puppet js` supports `await` (async bodies) and **times out with a clear error** ("no puppet tab
  responding") — it never hangs.
- Big payloads → file path, not stdout.

## Key technical gotchas

- **SPA capture triggers.** Capturing only on `window.load` misses client-side route changes
  (React/SPA sites like CARFAX). Poll `location.href` **plus** a debounced `MutationObserver`
  settle, or `history last` goes stale exactly while navigating in-app. This is the most likely
  thing to bite. (Originally this hooked `pushState`/`replaceState`; that is observable from the
  page — `pushState.toString()` stops reporting `[native code]` — so it now polls, like the feed.)
- **Async content.** Content lands after navigation on SPAs, so `puppet js` must support
  `return await waitFor("[selector]")` with a timeout.
- **The big payoff of `puppet js`:** it runs in the page's origin with the human's cookies and a
  cleared session, so `puppet js 'return await fetch("/api/…").then(r=>r.json())'` turns the
  trusted tab into a clean JSON API client — no HTML scraping, no fingerprint, because the request
  *is* same-origin from a trusted page. This may obsolete DOM-scraping entirely for some sites.
- **Synthetic events.** `el.click()` is `isTrusted=false`; most sites (incl. navigation links)
  don't care, but the most hardened flows occasionally do. A risk, not a blocker.
- **Cross-origin iframes** (e.g. a DataDome CAPTCHA in a `captcha-delivery.com` iframe) aren't
  reachable from the parent userscript — which is fine: the **human solves it**, then the AI
  resumes. That's the cohabitation model working as intended.

## Security model

The daemon executes arbitrary JS in a logged-in browser, and (per topology) is LAN-reachable, so:

- **Bind to the specific LAN interface only** — never the public interface.
- **Require a shared secret** header on every request (CLI and userscript).
- **Hard domain-scope the userscript** (`@match`) so the AI can't wander into unrelated tabs
  (banking, email).
- Captured HTML carries session PII — keep it on the local host.
- Arbitrary `puppet js` is acceptable here (unlike a web-reachable eval) because the daemon is
  reachable only by the authenticated CLI + the scoped userscript, and every command the AI runs
  is visible in the session transcript.

## Development strategy — mostly AI-driven, headless

The userscript logic is environment-agnostic; GM is just "run this JS on matching pages before
page scripts." **Playwright's `add_init_script` is the same hook.** Dev loop:

1. Spin a headless Firefox (Playwright), inject the userscript body via `add_init_script`.
2. Point it at **local fixture pages** that fake the hard parts: a `pushState` SPA route change,
   delayed async content, a button to click.
3. Run the real `puppet` CLI against it and assert round-trips (capture lands in history,
   `puppet js` returns, click triggers a fresh capture, timeout fires when no tab, etc.).

This is a CI-like loop the AI can iterate on **fully autonomously**.

Caveats:
- **Fingerprint irony is a non-issue.** Headless is detectable, but that only matters against real
  DataDome on real CARFAX. Dev tests benign local fixtures; production uses real human Firefox.
- **One ~5-line transport shim differs dev vs prod.** Production uses `GM_xmlhttpRequest`
  (bypasses CORS). The headless-injected script can't call GM APIs, so in dev it uses plain
  `fetch` and the daemon sends permissive CORS headers. The script picks via
  `typeof GM_xmlhttpRequest`. Everything else (capture, eval, history, SPA hooks) is identical.

**Only human-in-the-loop moment:** once, at the end — install the GM userscript in real Firefox
and confirm an end-to-end hit on actual CARFAX passes DataDome in the live session (~2 min).

## Build phases

- **P0 — skeleton:** daemon + CLI + a userscript that captures-on-load and answers `puppet js`,
  plus a headless Playwright fixture harness. Smoke: `puppet js 'return location.href'`.
- **P1 — observation:** history timeline + SPA capture triggers (pushState/MutationObserver).
  Smoke: navigate a fixture SPA and watch `history last` track it.
- **P2 — ergonomics:** sugar verbs, `status`, timeouts/clear errors, file-output for big captures.
- **P3 — first real target (CARFAX):** `puppet js 'return await fetch("/search/api/…")…'` to pull
  CARFAX's own JSON from the trusted session; dump into a cache layout an offline pipeline can
  consume. This replaces the geckodriver/Camoufox fetch layer.

## Recommended stack

- Userscript manager: Violentmonkey or Tampermonkey (Firefox).
- Daemon + CLI: **Python** (matches existing tooling; Playwright already available for the dev
  harness). Node is a fine alternative.
- The daemon is identical if you later graduate to a WebExtension + native messaging; the only
  thing GM costs you is needing the daemon as an HTTP server. The `puppet` UX doesn't change.

## Open decisions to confirm at implementation time

1. GM userscript first (recommended) vs. jump straight to a WebExtension + native messaging.
2. Python vs Node for daemon/CLI.
3. Capture storage location (e.g. `~/.puppet/`), since `puppet` is general-purpose, not project-specific.
4. Repo home (standalone — it is not CARFAX-specific).

## Example session (CARFAX)

```
puppet goto 'https://www.carfax.com/search?make=BMW&model=M4&...'
puppet history last                      # → ~/.puppet/cap-007.html  {url, ts}
puppet js 'return await fetch("/search/api/...").then(r=>r.json())'   # the real prize
# (human solves a DataDome CAPTCHA if one appears, then:)
puppet js 'return location.href'
```

## Origin

Came out of the "mid-life-crisis" CARFAX car-ranking pipeline, where DataDome blocked every
automated fetch transport (geckodriver advertised `navigator.webdriver=true`; Camoufox hit a
flagged IP). puppet is the durable unblock: drive the human's real session instead of forging a
fake one. The CARFAX offline pipeline (report build → VIN decode → grove projection) is unchanged;
only the fetch layer is replaced.
