# The feed — raw page capture for offline extraction

A capture path with **no automation at all**: you browse normally, and any page that matches a
site rule *and* contains your terms is saved to disk. Nothing navigates, clicks, logs in or
fetches in the background — the script only reads the page you already have open. That sidesteps
the anti-bot problem entirely (there is no bot) and works where scraping does not, notably
Facebook Marketplace.

### The split: a raw feed, parsed offline

The userscript is a **dumb pipe**. It decides only *whether* a page is interesting and ships the
raw HTML; it holds no knowledge of any site's markup and never parses a listing. All meaning is
applied by an offline parser reading the stored feed — the same separation as the puppet crawlers
versus `build_grove.py`, and for the same reason: captures are manual and expensive, so store once
and re-parse as often as the parser improves. Improving extraction must never mean re-browsing.

It also means **the script almost never needs reinstalling**, which matters because a reinstall is
a trip to another machine. Terms, match mode, auto-vs-manual, thresholds and how it notifies all
live in the feed rules file, re-read by the daemon on every page load and route change. Edit it,
reload the tab, done. A rule for a **brand-new domain** also needs a new `@match` line; the daemon
adds it to the generated script automatically, so Violentmonkey picks it up on its next update
check (or force-update the script).

The feed shares the control channel's userscript, daemon and secret — see the main
[README](./README.md). Matching is **server-side**: the script reports its URL to `GET /config`
and is told which rule (if any) applies, so there is one implementation of the rules, not two.

### Setup

1. Point the feed where your parser reads (optional — defaults are `~/.puppet/feed/` and
   `~/.puppet/feed.json`), in `~/.puppet/config.json`:

       "feed": {"dir": "~/spaces/mid-life-crisis/_cache/captures",
                "rules": "~/spaces/mid-life-crisis/_cache/capture_config.json",
                "desktopNotify": false}

2. Run the daemon (`puppet daemon`, add `--notify` for a desktop notification per capture) and
   install the script from the URL it prints (`puppet install` prints it again).

3. Browse. You get a notification per capture — `saved · porsche, 911`. `puppet feed` lists the
   latest captures.

### What gets stored

    <feed dir>/index.jsonl                   append-only manifest, one line per capture
    <feed dir>/<site>/<ts>-<slug>-<sha6>.html.gz   the page, gzipped (~10-250x)
    <feed dir>/<site>/<ts>-<slug>-<sha6>.json      url, title, matched terms, hashes, sizes
    <feed dir>/<site>/seen.json         dedupe ledger

Names come from the **URL**, not the title: an SPA's title is often useless (every Facebook page
is `(1) Facebook`), which produced a directory of identically-named files. The `sha6` suffix
exists because two pages settling in the same second collided on the stem, and the later write
silently clobbered the earlier capture.

**Dedupe is on visible text, not bytes.** A key of `path?query | hash(body.innerText)` is used by
both ends. Hashing the markup does not work: an SPA rewrites tokens and timestamps on every
render, so two captures of the identical listing set differ in bytes while the human saw no
change. Keep the feed dir out of git — raw page dumps carry session PII.

### Configuring

The rules file, created with an empty `sites` list on first run:

    {
      "settleMs": 1500, "maxSettleMs": 15000, "pollMs": 500,
      "notify": "notification",
      "sites": [
        { "name": "fb-marketplace",          // becomes the folder name
          "hostSuffix": "facebook.com",      // host must equal or end with this
          "pathPrefix": "/marketplace/",     // narrow within the @match
          "urlRegex": null,                  // optional extra constraint
          "terms": ["porsche", "911"],
          "mode": "any",                     // "any" | "all"
          "auto": true,                      // false = hotkey only
          "minChars": 2000 }                 // ignore half-rendered pages
      ]
    }

Rules are **data, not code** — a config endpoint that shipped functions would be a remote-code
channel into every page the script runs on, so matching is declarative and evaluated by the daemon. `minRecaptureSec` (default 900) and
`recaptureRules` (`[{"urlRegex": "/item/", "minRecaptureSec": 600}]`) rate-limit re-saving one
URL whose visible text keeps shifting (relative timestamps, notification counts).

`auto: false` gives purely on-demand capture: **alt+shift+S**, or "Capture this page now" in the
userscript menu. Manual capture ignores both the term filter and dedupe, so you can always force a
save.

`notify` picks how it tells you, and only one option touches the page:

| mode | mechanism | page footprint |
|---|---|---|
| `notification` *(default)* | `GM_notification`, from the extension | **none** |
| `badge` | small fixed-position div | a DOM node page scripts can see |
| `menu` | status as the userscript menu caption | **none** |
| `none` | silent; the daemon log is the record | **none** |

The daemon can also signal from outside the browser entirely: `puppet daemon --notify` fires `notify-send`
per capture (best-effort; silently does nothing with no display).

### Notes

- **SPA-aware without touching the page.** Navigation is detected by polling `location.href`
  (`pollMs`). It deliberately does **not** patch `history.pushState`/`replaceState`: patching is
  observable from the page (`pushState.toString()` stops reporting `[native code]`) and the site's
  own router reads those APIs.
- **Settle detection.** It waits for a quiet period with no DOM mutations before saving, so a
  lazily-rendered feed is captured whole; `maxSettleMs` fires anyway on pages that never stop
  mutating.
- **Terms match `body.innerText`**, so they match what you can actually see rather than incidental
  markup.
- The daemon understands no site's markup. For the feed it is a sink, and it stays that way.
