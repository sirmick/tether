# capture — passive page feed (`collector.py` + `passive-capture.user.js`)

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
live in `_cache/capture_config.json`, served at `/config` and re-read on every page load. Edit
that file, reload the tab, done. The *only* change that still requires a reinstall is adding a
`@match` line for a brand-new domain — that is static userscript metadata, ungeneratable at
runtime.

### Setup

1. **Run the collector** (leave it up while you browse):

       GROVE_CACHE=_cache python3 bin/collector.py --notify

   Loopback by default. If the browser is on another machine, bind the interface it can reach —
   `--host 192.168.2.102` — rather than `0.0.0.0`, which would expose a file-writing service on
   every interface this box has.

2. **Install by URL**, the way puppet serves its script:

       http://<host>:8899/passive-capture.user.js

   `http://<host>:8899/` is an install page with a button. **The script is generated per request**:
   `COLLECTOR`, `@connect` and `@downloadURL` are bound to the host you fetched it from, so
   installing from a LAN address just works with no hand-editing. (The `Host` header is validated
   against a charset allowlist before substitution, so it cannot inject into the script.)

3. Browse. You get a desktop notification per capture — `saved · porsche, 911`.

### What gets stored

    _cache/captures/index.jsonl              append-only manifest, one line per capture
    _cache/captures/<site>/<ts>-<slug>-<sha6>.html.gz   the page, gzipped (~10-250x)
    _cache/captures/<site>/<ts>-<slug>-<sha6>.json      url, title, matched terms, hashes, sizes
    _cache/captures/<site>/seen.json         dedupe ledger

Names come from the **URL**, not the title: an SPA's title is often useless (every Facebook page
is `(1) Facebook`), which produced a directory of identically-named files. The `sha6` suffix
exists because two pages settling in the same second collided on the stem, and the later write
silently clobbered the earlier capture.

**Dedupe is on visible text, not bytes.** A key of `path?query | hash(body.innerText)` is used by
both ends. Hashing the markup does not work: an SPA rewrites tokens and timestamps on every
render, so two captures of the identical listing set differ in bytes while the human saw no
change. `_cache/captures/` is gitignored — raw page dumps stay local.

### Configuring

`_cache/capture_config.json`, created with defaults on first run:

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
channel into every page the script runs on, so matching is declarative and evaluated in the script.

`auto: false` gives purely on-demand capture: **alt+shift+S**, or "Capture this page now" in the
userscript menu. Manual capture ignores both the term filter and dedupe, so you can always force a
save.

`notify` picks how it tells you, and only one option touches the page:

| mode | mechanism | page footprint |
|---|---|---|
| `notification` *(default)* | `GM_notification`, from the extension | **none** |
| `badge` | small fixed-position div | a DOM node page scripts can see |
| `menu` | status as the userscript menu caption | **none** |
| `none` | silent; the collector log is the record | **none** |

The collector can also signal from outside the browser entirely: `--notify` fires `notify-send`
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
- The collector understands no site. It is a sink, and it stays that way.
