// puppet — browser-side core. Environment-agnostic: runs identically under a
// Greasemonkey userscript (production) and Playwright's add_init_script (dev).
//
// The ONLY thing that differs dev vs prod is the transport: production uses
// GM_xmlhttpRequest (bypasses CORS, reaches the LAN daemon); dev has no GM APIs,
// so it falls back to plain fetch + permissive CORS from the daemon. The script
// picks automatically via `typeof GM_xmlhttpRequest`.
//
// Config arrives as window.__PUPPET_CFG = { daemon, secret, scope?, pollTimeout? }.

function __puppetStart(cfg) {
  'use strict';

  // Only the top frame is "the tab". Subframes (ads, widgets, captcha iframes)
  // must not capture or compete for commands — otherwise `puppet js` answers
  // come from whichever frame polls first, and fetch/querySelector hit the
  // wrong origin/DOM.
  if (window.top !== window.self) {
    console.log('[puppet] subframe ignored:', location.href);
    return;
  }

  const DAEMON = cfg.daemon.replace(/\/+$/, '');
  const SECRET = cfg.secret;
  const POLL_TIMEOUT = (cfg.pollTimeout || 25) * 1000;
  const useGM = typeof GM_xmlhttpRequest !== 'undefined';
  const VER = (typeof GM_info !== 'undefined' && GM_info.script) ? GM_info.script.version : 'dev';
  const TABID = Math.random().toString(36).slice(2, 8);
  console.log('[puppet] transport:', useGM ? 'GM_xmlhttpRequest' : 'fetch', '| version', VER, '| tab', TABID);

  // ---- transport shim (the ~5 lines that differ dev vs prod) ----------------
  function req(method, path, body) {
    const url = DAEMON + path;
    const headers = {
      'X-Puppet-Secret': SECRET,
      'X-Puppet-Tab': TABID,
      'X-Puppet-Ver': VER,
      'X-Puppet-Visible': String(document.visibilityState === 'visible'),
      'X-Puppet-Url': location.href,
    };
    if (body) headers['Content-Type'] = 'application/json';
    const data = body ? JSON.stringify(body) : null;

    if (useGM) {
      return new Promise((resolve, reject) => {
        GM_xmlhttpRequest({
          method, url, headers, data,
          timeout: POLL_TIMEOUT + 10000,
          onload: (r) => {
            if (r.status === 204 || !r.responseText) return resolve(null);
            try { resolve(JSON.parse(r.responseText)); } catch (e) { resolve(null); }
          },
          onerror: () => reject(new Error('xhr error')),
          ontimeout: () => reject(new Error('xhr timeout')),
        });
      });
    }
    return fetch(url, { method, headers, body: data }).then((r) => {
      if (r.status === 204) return null;
      return r.text().then((t) => (t ? JSON.parse(t) : null));
    });
  }

  // ---- helper exposed to evaluated code -------------------------------------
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

  // ---- capture (the observation channel) ------------------------------------
  let lastUrl = null;

  function capture() {
    lastUrl = location.href;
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

  function maybeCapture(force) {
    // Dedupe by URL: SPA route changes (new URL) capture; mere DOM churn doesn't.
    // Which tab's captures actually get stored is decided by the daemon (active
    // tab only) — the tab keeps polling/capturing even when backgrounded, since
    // the human's terminal (not the browser) holds focus while the AI drives.
    if (!force && location.href === lastUrl) return;
    capture();
  }

  let debTimer = null;
  function scheduleCapture() {
    clearTimeout(debTimer);
    debTimer = setTimeout(() => maybeCapture(false), 600);
  }

  // SPA triggers: pushState/replaceState/popstate/hashchange + a settled DOM.
  for (const m of ['pushState', 'replaceState']) {
    const orig = history[m];
    history[m] = function () {
      const r = orig.apply(this, arguments);
      scheduleCapture();
      return r;
    };
  }
  window.addEventListener('popstate', scheduleCapture);
  window.addEventListener('hashchange', scheduleCapture);
  try {
    new MutationObserver(scheduleCapture).observe(document.documentElement, {
      childList: true,
      subtree: true,
    });
  } catch (e) {}

  maybeCapture(true); // initial landing
  window.addEventListener('load', () => maybeCapture(true));
  // On switching to this tab, capture immediately so the daemon sees it became
  // the foreground tab (visible=true) and routes commands here.
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') maybeCapture(true);
  });

  // ---- command poll loop ----------------------------------------------------
  async function pollLoop() {
    for (;;) {
      // Always poll — even when backgrounded. The daemon decides which single
      // tab is active and only routes commands there; everyone else gets 204.
      let cmd = null;
      try {
        cmd = await req('GET', '/poll');
      } catch (e) {
        if (!pollLoop._warned) { console.warn('[puppet] poll error (backing off):', e && (e.message || e)); pollLoop._warned = true; }
        await new Promise((r) => setTimeout(r, 1500)); // daemon down; back off
        continue;
      }
      if (!cmd || !cmd.id) continue;

      let payload;
      try {
        const value = await runCode(cmd.code);
        payload = { id: cmd.id, ok: true, value };
      } catch (e) {
        payload = { id: cmd.id, ok: false, error: String((e && e.stack) || e) };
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
  pollLoop();

  // Startup self-test: prove (or disprove) we can reach the daemon, loudly.
  req('GET', '/status')
    .then((s) => console.log('[puppet] daemon reachable, /status ->', s))
    .catch((e) => console.error('[puppet] daemon UNREACHABLE:', e && (e.message || e)));

  console.log('[puppet] attached', location.href, '->', DAEMON);
}

// Auto-start when config is present (GM header or dev harness sets __PUPPET_CFG).
(function () {
  const cfg =
    (typeof window !== 'undefined' && window.__PUPPET_CFG) ||
    (typeof __PUPPET_CFG !== 'undefined' && __PUPPET_CFG) ||
    null;
  if (cfg) __puppetStart(cfg);
})();
