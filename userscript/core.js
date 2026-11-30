// tether — browser-side core. Environment-agnostic: runs identically under a
// Greasemonkey userscript (production) and Playwright's add_init_script (dev).
//
// Two channels over one authenticated transport:
//
//   control  long-poll the daemon for JS to eval; report every page/route change
//            to the daemon's history so a driver can see where a navigation landed.
//   feed     when a page matches a feed rule (and its terms), wait for the DOM to
//            settle and ship the raw HTML for offline extraction. A dumb pipe: it
//            never parses a listing and knows no site's markup.
//
// Which channel is live on a URL is decided by the daemon (GET /config), re-asked
// on every route change. Feed-only sites are never driven.
//
// The ONLY thing that differs dev vs prod is the transport: production uses
// GM_xmlhttpRequest (bypasses CORS, reaches the LAN daemon); dev has no GM APIs,
// so it falls back to plain fetch + permissive CORS from the daemon. The script
// picks automatically via `typeof GM_xmlhttpRequest`.
//
// Config arrives as window.__PUPPET_CFG = { daemon, secret, scope?, pollTimeout?, allow? }
// where allow = { globs: [control match patterns], feeds: [{host, path}] }.
//
// Scope is fail-closed. `allow` ({globs, hosts}) is the allowlist this script was built with;
// every request is checked against it (and against the pause switch) in send(), so a page that
// isn't on the list — a stale install with a wider @match, an SPA wandering off-site — never
// produces a single request. No `allow` at all means the dev harness, which allows everything.

function __puppetStart(cfg) {
  'use strict';

  // Only the top frame is "the tab". Subframes (ads, widgets, captcha iframes)
  // must not capture or compete for commands — otherwise `puppet js` answers
  // come from whichever frame polls first, and fetch/querySelector hit the
  // wrong origin/DOM.
  if (window.top !== window.self) {
    console.log('[tether] subframe ignored:', location.href);
    return;
  }

  // ---- scope: the allowlist, checked before anything leaves the page ----------
  function globToRe(g) {
    // A userscript match pattern: scheme://host/path; *.host also matches host itself.
    const m = /^(\*|https?|file):\/\/([^/]*)(\/.*)$/.exec(g);
    if (!m) return null;
    const lit = (x) => x.replace(/[.+?^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*');
    const host = m[2] === '*' ? '[^/]*'
      : m[2].startsWith('*.') ? `(?:[^/]*\\.)?${lit(m[2].slice(2))}` : lit(m[2]);
    return new RegExp(`^${m[1] === '*' ? 'https?' : m[1]}://${host}${lit(m[3])}$`);
  }
  const ALLOW = cfg.allow || null;
  const allowRes = ALLOW ? (ALLOW.globs || []).map(globToRe).filter(Boolean) : [];
  function allowed(href) {
    if (!ALLOW) return true;
    let u;
    try { u = new URL(href); } catch (e) { return false; }
    const h = u.hostname;
    return allowRes.some((re) => re.test(href)) ||
      (ALLOW.feeds || []).some((f) => (h === f.host || h.endsWith('.' + f.host)) &&
        u.pathname.startsWith(f.path || '/'));
  }
  if (!allowed(location.href)) return;   // not ours: no listeners, no requests, nothing

  // ---- the browser-local kill switch (Violentmonkey menu) -----------------------
  const PAUSE_KEY = 'tether_paused';
  let memPaused = false;
  const isPaused = () => (typeof GM_getValue === 'function' ? !!GM_getValue(PAUSE_KEY, false) : memPaused);

  const DAEMON = cfg.daemon.replace(/\/+$/, '');
  const SECRET = cfg.secret;
  const POLL_TIMEOUT = (cfg.pollTimeout || 25) * 1000;
  const useGM = typeof GM_xmlhttpRequest !== 'undefined';
  const VER = (typeof GM_info !== 'undefined' && GM_info.script) ? GM_info.script.version : 'dev';
  const TABID = Math.random().toString(36).slice(2, 8);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // Session continuity across navigations: a full page load replaces this script
  // instance (new TABID). On unload we leave our id behind; the next instance in
  // this browser picks it up within a few seconds and reports it as X-Puppet-Prev,
  // so the daemon can hand the driving session (and any pin) to the new page.
  // GM storage is invisible to the page; dev (no GM) uses sessionStorage.
  const PREV_KEY = 'tether_prev';
  const gmStore = typeof GM_setValue === 'function' && typeof GM_getValue === 'function';
  let PREV = '';
  try {
    const raw = gmStore ? GM_getValue(PREV_KEY, '') : sessionStorage.getItem(PREV_KEY);
    const p = raw ? JSON.parse(raw) : null;
    if (p && p.id !== TABID && Date.now() - p.ts < 15000) PREV = p.id;
    if (p) { gmStore ? GM_setValue(PREV_KEY, '') : sessionStorage.removeItem(PREV_KEY); }
  } catch (e) {}
  window.addEventListener('pagehide', () => {
    const v = JSON.stringify({ id: TABID, ts: Date.now() });
    try { gmStore ? GM_setValue(PREV_KEY, v) : sessionStorage.setItem(PREV_KEY, v); } catch (e) {}
  });
  console.log('[tether] transport:', useGM ? 'GM_xmlhttpRequest' : 'fetch', '| version', VER, '| tab', TABID);

  // ---- transport shim (the ~5 lines that differ dev vs prod) ----------------
  // Resolves to {status, body}; rejects on network failure — or without touching the network
  // when this browser is paused or the page has left the allowlist.
  function send(method, path, body, timeout) {
    if (isPaused()) return Promise.reject(new Error('paused in this browser'));
    if (!allowed(location.href)) return Promise.reject(new Error('page not on the allowlist'));
    const url = DAEMON + path;
    const headers = {
      'X-Puppet-Secret': SECRET,
      'X-Puppet-Tab': TABID,
      'X-Puppet-Ver': VER,
      'X-Puppet-Visible': String(document.visibilityState === 'visible'),
      'X-Puppet-Url': location.href,
    };
    if (PREV) headers['X-Puppet-Prev'] = PREV;
    if (body) headers['Content-Type'] = 'application/json';
    const data = body ? JSON.stringify(body) : null;
    const parse = (t) => { try { return t ? JSON.parse(t) : null; } catch (e) { return null; } };

    if (useGM) {
      return new Promise((resolve, reject) => {
        GM_xmlhttpRequest({
          method, url, headers, data,
          timeout: timeout || POLL_TIMEOUT + 10000,
          onload: (r) => resolve({ status: r.status, body: parse(r.responseText) }),
          onerror: () => reject(new Error('xhr error')),
          ontimeout: () => reject(new Error('xhr timeout')),
        });
      });
    }
    return fetch(url, { method, headers, body: data })
      .then((r) => r.text().then((t) => ({ status: r.status, body: parse(t) })));
  }

  // Like send(), but treats any non-2xx as an error (a 401 is a wrong secret,
  // not "idle" — saying so loudly saves a lot of guessing).
  function req(method, path, body, timeout) {
    return send(method, path, body, timeout).then((r) => {
      if (r.status === 401) throw new Error('401 unauthorized — script secret does not match the daemon; reinstall from the install URL');
      if (r.status < 200 || r.status >= 300) throw new Error('HTTP ' + r.status);
      return r.status === 204 ? null : r.body;
    });
  }

  // ---- GM storage, with an in-memory stand-in for dev ------------------------
  // (Not localStorage: that is the page's storage, and the page can see it.)
  const mem = {};
  const getValue = async (k, d) =>
    typeof GM_getValue === 'function' ? GM_getValue(k, d) : (k in mem ? mem[k] : d);
  const setValue = async (k, v) =>
    typeof GM_setValue === 'function' ? GM_setValue(k, v) : (mem[k] = v);

  // ---- what the daemon says this URL gets ------------------------------------
  // { control: bool, feed: { settleMs, maxSettleMs, pollMs, notify, site|null } }
  let conf = { control: false, feed: { site: null } };

  async function refreshConf() {
    conf = await req('GET', '/config', null, 10000);
    return conf;
  }

  // ==========================================================================
  // control channel
  // ==========================================================================

  function waitFor(sel, timeout) {
    timeout = timeout || 10000;
    return new Promise((resolve, reject) => {
      const hit = document.querySelector(sel);
      if (hit) return resolve(hit);
      const t0 = Date.now();
      const iv = setInterval(() => {
        const el = document.querySelector(sel);
        if (el) { clearInterval(iv); resolve(el); }
        else if (Date.now() - t0 > timeout) {
          clearInterval(iv);
          reject(new Error('waitFor timeout: ' + sel));
        }
      }, 100);
    });
  }

  async function runCode(code) {
    // Wrap in an async IIFE so `return` and top-level `await` both work.
    const fn = new Function('waitFor', '"use strict"; return (async () => {\n' + code + '\n})();');
    const v = await fn(waitFor);
    return v === undefined ? null : v;
  }

  // History: the driver's view of where the tab is. Deduped by URL — SPA route
  // changes (new URL) capture; mere DOM churn doesn't. Which tab's captures get
  // stored is decided by the daemon (active tab only).
  let lastHistUrl = null;

  function historyCapture(force) {
    if (!conf.control) return;
    if (!force && location.href === lastHistUrl) return;
    lastHistUrl = location.href;
    let html = '';
    try { html = document.documentElement.outerHTML; } catch (e) {}
    req('POST', '/capture', {
      url: location.href,
      ts: new Date().toISOString(),
      tab: cfg.scope || location.host,
      title: document.title,
      html,
    }).catch(() => {});
  }

  async function pollLoop() {
    for (;;) {
      if (!conf.control) { await sleep(1000); continue; }  // route may change scope
      // Always poll — even when backgrounded. The daemon decides which single
      // tab is active and only routes commands there; everyone else gets 204.
      let cmd = null;
      try {
        cmd = await req('GET', '/poll');
      } catch (e) {
        if (!pollLoop._warned) { console.warn('[tether] poll error (backing off):', e && (e.message || e)); pollLoop._warned = true; }
        await sleep(1500); // daemon down; back off
        continue;
      }
      if (!cmd || !cmd.id) continue;

      let payload;
      try {
        const value = await runCode(cmd.code);
        payload = { id: cmd.id, ok: true, value };
      } catch (e) {
        // Firefox's e.stack omits the message, so always lead with name: message.
        const head = e && e.message !== undefined ? `${e.name || 'Error'}: ${e.message}` : String(e);
        const stack = e && e.stack ? String(e.stack).split('\n').slice(0, 4).join('\n') : '';
        payload = { id: cmd.id, ok: false, error: stack ? `${head}\n${stack}` : head };
      }
      try {
        await req('POST', '/result', payload);
      } catch (e) {
        // Most likely a non-serializable return value (e.g. a DOM node).
        try {
          await req('POST', '/result', {
            id: cmd.id,
            ok: false,
            error: 'result not serializable (return a JSON value, not a DOM node): ' + String(e),
          });
        } catch (_) {}
      }
    }
  }

  // ==========================================================================
  // feed channel
  // ==========================================================================

  const SEEN_KEY = 'pc_seen_v2';
  const SEEN_MAX = 400;
  let feedBusy = false;
  let badgeEl = null;
  let menuStatus = null;
  let menuId = null;

  const feedSite = () => (conf.feed && conf.feed.site) || null;

  function viaBadge(text, ms) {
    if (!document.body) return;
    if (!badgeEl) {
      badgeEl = document.createElement('div');
      Object.assign(badgeEl.style, {
        position: 'fixed', bottom: '14px', right: '14px', zIndex: 2147483647,
        font: '12px/1.4 -apple-system, system-ui, sans-serif', color: '#fff',
        background: 'rgba(20,20,22,.88)', padding: '6px 10px', borderRadius: '6px',
        pointerEvents: 'none', transition: 'opacity .3s', maxWidth: '280px',
      });
      document.body.appendChild(badgeEl);
    }
    badgeEl.textContent = `capture: ${text}`;
    badgeEl.style.opacity = '1';
    clearTimeout(viaBadge._t);
    viaBadge._t = setTimeout(() => { if (badgeEl) badgeEl.style.opacity = '0'; }, ms);
  }

  // How the feed tells the human; only `badge` touches the page.
  function notify(text, ms = 3500) {
    const mode = (conf.feed && conf.feed.notify) || 'notification';
    if (mode === 'none') return;
    if (mode === 'badge') return viaBadge(text, ms);
    if (mode === 'menu') { menuStatus = text; return refreshMenu(); }
    if (typeof GM_notification !== 'function') return console.log('[tether]', text);
    try {
      const site = feedSite();
      GM_notification({ title: `capture · ${site ? site.name : 'tether'}`, text,
        timeout: Math.min(ms, 8000), silent: true });
    } catch (e) {
      viaBadge(text, ms);
    }
  }

  function refreshMenu() {
    if (typeof GM_registerMenuCommand !== 'function') return;
    const label = menuStatus ? `Capture this page now  (${menuStatus})` : 'Capture this page now';
    try {
      menuId = GM_registerMenuCommand(label, () => feedCapture({ manual: true }),
        menuId ? { id: menuId, autoClose: true } : undefined);
    } catch (e) {
      GM_registerMenuCommand(label, () => feedCapture({ manual: true }));
    }
  }

  function hash(str) {
    let h = 5381;
    for (let i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0;
    return (h >>> 0).toString(36);
  }

  async function getSeen() {
    try { return JSON.parse(await getValue(SEEN_KEY, '[]')) || []; } catch (e) { return []; }
  }

  async function markSeen(key) {
    const seen = await getSeen();
    seen.push(key);
    while (seen.length > SEEN_MAX) seen.shift();
    await setValue(SEEN_KEY, JSON.stringify(seen));
  }

  async function feedCapture({ manual = false } = {}) {
    const site = feedSite();
    if (!site) { if (manual) notify('no feed rule for this page'); return; }
    if (feedBusy || !document.body) return;
    const text = document.body.innerText || '';
    if (!manual && text.length < (site.minChars || 0)) return;

    const terms = site.terms || [];
    const hay = text.toLowerCase();
    const hits = terms.filter((t) => hay.includes(String(t).toLowerCase()));
    const ok = manual || !terms.length ||
      (site.mode === 'all' ? hits.length === terms.length : hits.length > 0);
    if (!ok) return;

    // Dedupe on what was *visible*, not on the markup: an SPA rewrites tokens
    // and timestamps constantly, so byte-identical repeats essentially never
    // happen while the same listings are on screen.
    const textHash = hash(text);
    const key = `${location.pathname}${location.search}|${textHash}`;
    if (!manual && (await getSeen()).includes(key)) return;

    feedBusy = true;
    notify('saving…', 8000);
    let res = null;
    try {
      res = await req('POST', '/feed', {
        url: location.href,
        title: document.title,
        matched: hits,
        trigger: manual ? 'manual' : 'auto',
        textHash,
        html: document.documentElement.outerHTML,
      }, 30000);
    } catch (e) {
      notify(`daemon unreachable — ${e.message || e}`, 6000);
      return;
    } finally {
      feedBusy = false;
    }
    const status = (res && res.status) || 'saved';
    if (status === 'saved' || status === 'duplicate') await markSeen(key);
    notify(`${status} · ${hits.join(', ') || (manual ? 'manual' : 'page')}`);
  }

  // Settle detection: wait for a quiet period with no DOM mutations, so a lazily
  // rendered feed is captured whole; maxSettleMs fires anyway on pages that never
  // stop mutating (feeds, video, polling).
  let settleTimer = null;
  let hardTimer = null;

  function scheduleFeed() {
    const site = feedSite();
    if (!site || !site.auto) return;
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => { clearTimeout(hardTimer); feedCapture(); },
      conf.feed.settleMs || 1500);
  }

  function armFeed() {
    clearTimeout(hardTimer);
    clearTimeout(settleTimer);
    const site = feedSite();
    if (!site || !site.auto) return;
    hardTimer = setTimeout(() => feedCapture(), conf.feed.maxSettleMs || 15000);
    scheduleFeed();
  }

  // ==========================================================================
  // wiring
  // ==========================================================================

  function onDomReady(fn) {
    if (document.body) return fn();
    document.addEventListener('DOMContentLoaded', fn, { once: true });
  }

  let histTimer = null;
  function onMutation() {
    clearTimeout(histTimer);
    histTimer = setTimeout(() => historyCapture(false), 600);
    scheduleFeed();
  }

  // A route change: re-ask the daemon what this URL gets, then report it.
  async function onRoute() {
    try { await refreshConf(); } catch (e) { return; }
    historyCapture(false);
    armFeed();
  }

  // Pause/resume from the Violentmonkey menu. Takes effect in every tab at once: send()
  // reads the flag on each request, so a paused browser goes silent immediately.
  let pauseMenuId = null;
  function pauseMenu() {
    if (typeof GM_registerMenuCommand !== 'function') return;
    const label = isPaused() ? '▶ Resume tether (this browser)' : '⏸ Pause tether (this browser)';
    const toggle = () => {
      const next = !isPaused();
      if (typeof GM_setValue === 'function') GM_setValue(PAUSE_KEY, next); else memPaused = next;
      pauseMenu();
      notify(next ? 'paused — nothing is sent from this browser' : 'resumed');
    };
    try {
      pauseMenuId = GM_registerMenuCommand(label, toggle, pauseMenuId ? { id: pauseMenuId } : undefined);
    } catch (e) {
      GM_registerMenuCommand(label, toggle);
    }
  }
  pauseMenu();

  (async function boot() {
    // The daemon may be down when the page loads; keep trying, loudly once.
    for (let warned = false; ; ) {
      if (isPaused()) { await sleep(2000); continue; }   // quietly wait for a resume
      try { await refreshConf(); break; } catch (e) {
        if (!warned) { console.error('[tether] daemon UNREACHABLE:', e && (e.message || e)); warned = true; }
        await sleep(3000);
      }
    }
    console.log('[tether] attached', location.href, '->', DAEMON,
      '| control', conf.control, '| feed', feedSite() ? feedSite().name : '-');

    historyCapture(true); // initial landing
    window.addEventListener('load', () => historyCapture(true));
    // On switching to this tab, capture immediately so the daemon sees it became
    // the foreground tab (visible=true) and routes commands here.
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') historyCapture(true);
    });

    // SPAs change the URL without reloading. Poll for it rather than patching
    // history.pushState/replaceState: patching is visible to the page
    // (pushState.toString() stops reporting "[native code]") and the site's own
    // router reads those APIs. Polling touches nothing observable.
    let lastUrl = location.href;
    setInterval(() => {
      if (location.href === lastUrl) return;
      lastUrl = location.href;
      onRoute();
    }, (conf.feed && conf.feed.pollMs) || 500);

    // Heartbeat: re-ask /config every 20s. It picks up rule edits without a reload, and
    // lets the daemon tell a feed-only tab (which never long-polls) is still open.
    setInterval(() => { refreshConf().catch(() => {}); }, 20000);

    onDomReady(() => {
      try {
        new MutationObserver(onMutation)
          .observe(document.documentElement, { childList: true, subtree: true });
      } catch (e) {}
      window.addEventListener('keydown', (e) => {
        if (e.altKey && e.shiftKey && (e.key === 'S' || e.key === 's')) {
          e.preventDefault();
          feedCapture({ manual: true });
        }
      });
      refreshMenu();
      armFeed();
      const site = feedSite();
      if (site) notify(site.auto ? `watching ${site.name}` : `${site.name} — alt+shift+S to save`, 2500);
    });

    pollLoop();
  })();
}

// Auto-start when config is present (GM header or dev harness sets __PUPPET_CFG).
(function () {
  const cfg =
    (typeof window !== 'undefined' && window.__PUPPET_CFG) ||
    (typeof __PUPPET_CFG !== 'undefined' && __PUPPET_CFG) ||
    null;
  if (cfg) __puppetStart(cfg);
})();
