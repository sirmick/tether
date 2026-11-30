// ==UserScript==
// @name         Passive Page Capture
// @namespace    grove.local
// @version      2.0.0
// @description  Saves the HTML of pages you visit yourself, when the page matches a site rule and contains your terms. Never navigates, clicks, or fetches in the background. Terms and site rules come from the collector, so tuning them needs no reinstall.
// @author       grove
// @match        https://www.facebook.com/marketplace/*
// @match        https://www.autotempest.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM.xmlHttpRequest
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_registerMenuCommand
// @grant        GM_notification
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// @noframes
// ==/UserScript==

/* eslint-env browser, greasemonkey */
//
// This script is a dumb pipe. It decides *whether* a page is interesting and
// ships the raw HTML; it never parses a listing, and it holds no knowledge of
// any site's markup. All meaning is applied offline by the parser, so improving
// extraction never requires touching the browser.
//
// What still requires a reinstall: adding a @match line for a NEW DOMAIN (those
// are static metadata a userscript cannot generate). Everything else — terms,
// match mode, auto vs manual, thresholds, how it notifies — is served by the
// collector at /config and re-read on every page load.

(function () {
  'use strict';

  const COLLECTOR = 'http://127.0.0.1:8899';   // rewritten per-host when served
  const HISTORY_KEY = 'pc_seen_v2';
  const HISTORY_MAX = 400;

  // ─── transport ───────────────────────────────────────────────────────────

  const gmRequest = (typeof GM_xmlhttpRequest === 'function')
    ? GM_xmlhttpRequest
    : (typeof GM !== 'undefined' && GM.xmlHttpRequest);

  function request(opts) {
    return new Promise((resolve) => {
      if (!gmRequest) return resolve(null);
      gmRequest({
        timeout: 20000,
        ...opts,
        onload: (r) => resolve(r),
        onerror: () => resolve(null),
        ontimeout: () => resolve(null),
      });
    });
  }

  // ─── user-visible signalling (mechanism chosen by config.notify) ─────────

  let badgeEl = null;
  let menuStatus = null;
  let menuId = null;
  let notifyMode = 'notification';
  let siteName = 'capture';

  function viaBadge(text, ms) {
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

  function notify(text, ms = 3500) {
    if (notifyMode === 'none') return;
    if (notifyMode === 'badge') return viaBadge(text, ms);
    if (notifyMode === 'menu') { menuStatus = text; return refreshMenu(); }
    const fn = (typeof GM_notification === 'function')
      ? GM_notification
      : (typeof GM !== 'undefined' && GM.notification);
    if (!fn) return viaBadge(text, ms);
    try {
      fn({ title: `capture · ${siteName}`, text, timeout: Math.min(ms, 8000), silent: true });
    } catch {
      viaBadge(text, ms);
    }
  }

  function refreshMenu() {
    if (typeof GM_registerMenuCommand !== 'function') return;
    const label = menuStatus ? `Capture this page now  (${menuStatus})` : 'Capture this page now';
    try {
      menuId = GM_registerMenuCommand(label, () => capture({ manual: true }),
        menuId ? { id: menuId, autoClose: true } : undefined);
    } catch {
      GM_registerMenuCommand(label, () => capture({ manual: true }));
    }
  }

  // ─── helpers ─────────────────────────────────────────────────────────────

  function hash(str) {
    let h = 5381;
    for (let i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0;
    return (h >>> 0).toString(36);
  }

  async function getSeen() {
    try { return JSON.parse(await GM_getValue(HISTORY_KEY, '[]')) || []; } catch { return []; }
  }

  async function markSeen(key) {
    const seen = await getSeen();
    seen.push(key);
    while (seen.length > HISTORY_MAX) seen.shift();
    await GM_setValue(HISTORY_KEY, JSON.stringify(seen));
  }

  // Site rules arrive as data, never as code — a config endpoint that shipped
  // functions would be a remote-code channel into every page this runs on.
  function siteMatches(rule, u) {
    const host = String(rule.hostSuffix || '');
    if (host && !(u.host === host || u.host.endsWith('.' + host))) return false;
    if (rule.pathPrefix && !u.pathname.startsWith(rule.pathPrefix)) return false;
    if (rule.urlRegex) {
      try { if (!new RegExp(rule.urlRegex).test(u.href)) return false; } catch { return false; }
    }
    return true;
  }

  function resolveSite(config) {
    let u;
    try { u = new URL(location.href); } catch { return null; }
    return (config.sites || []).find((r) => siteMatches(r, u)) || null;
  }

  // ─── capture ─────────────────────────────────────────────────────────────

  let config = null;
  let site = null;
  let busy = false;

  function matchedTerms(text) {
    const hay = text.toLowerCase();
    return (site.terms || []).filter((t) => hay.includes(String(t).toLowerCase()));
  }

  async function capture({ manual = false } = {}) {
    if (busy || !site) return;
    const text = document.body ? document.body.innerText || '' : '';
    if (!manual && text.length < (site.minChars || 0)) return;

    const hits = matchedTerms(text);
    const terms = site.terms || [];
    const ok = manual || !terms.length ||
      (site.mode === 'all' ? hits.length === terms.length : hits.length > 0);
    if (!ok) return;

    // Dedupe on what was *visible*, not on the markup: an SPA rewrites tokens
    // and timestamps constantly, so byte-identical repeats essentially never
    // happen while the same listings are on screen.
    const textHash = hash(text);
    const key = `${location.pathname}${location.search}|${textHash}`;
    if (!manual && (await getSeen()).includes(key)) return;

    busy = true;
    notify('saving…', 8000);
    const res = await request({
      method: 'POST',
      url: `${COLLECTOR}/capture`,
      headers: { 'Content-Type': 'application/json' },
      data: JSON.stringify({
        site: site.name,
        url: location.href,
        title: document.title,
        matched: hits,
        trigger: manual ? 'manual' : 'auto',
        textHash,
        html: document.documentElement.outerHTML,
      }),
    });
    busy = false;

    if (!res || res.status < 200 || res.status >= 300) {
      notify('collector unreachable — is bin/collector.py running?', 6000);
      return;
    }
    let status = 'saved';
    try { status = JSON.parse(res.responseText).status || 'saved'; } catch { /* keep default */ }
    await markSeen(key);
    notify(`${status} · ${hits.join(', ') || 'manual'}`);
  }

  // ─── when to look ────────────────────────────────────────────────────────

  let settleTimer = null;
  let hardTimer = null;

  function scheduleCapture() {
    if (!site || !site.auto) return;
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => { clearTimeout(hardTimer); capture(); },
      config.settleMs || 1500);
  }

  function armForCurrentUrl() {
    clearTimeout(hardTimer);
    // Fire once regardless: feeds, video and polling can mutate forever.
    hardTimer = setTimeout(() => capture(), config.maxSettleMs || 15000);
    scheduleCapture();
  }

  // ─── bootstrap ───────────────────────────────────────────────────────────

  (async function start() {
    const res = await request({ method: 'GET', url: `${COLLECTOR}/config` });
    if (!res || res.status !== 200) {
      notify('collector unreachable — no config, staying idle', 6000);
      return;
    }
    try { config = JSON.parse(res.responseText); } catch { return; }

    notifyMode = config.notify || 'notification';
    site = resolveSite(config);
    if (!site) return;              // @match is broader than the rules; that's fine
    siteName = site.name;

    new MutationObserver(scheduleCapture)
      .observe(document.body, { childList: true, subtree: true });

    // SPAs change the URL without reloading. Poll for it rather than patching
    // history.pushState/replaceState: patching is visible to the page
    // (pushState.toString() stops reporting "[native code]") and the site's own
    // router reads those APIs. Polling touches nothing observable.
    let lastUrl = location.href;
    setInterval(() => {
      if (location.href === lastUrl) return;
      lastUrl = location.href;
      site = resolveSite(config);
      if (site) { siteName = site.name; armForCurrentUrl(); }
    }, config.pollMs || 500);

    window.addEventListener('keydown', (e) => {
      if (e.altKey && e.shiftKey && (e.key === 'S' || e.key === 's')) {
        e.preventDefault();
        capture({ manual: true });
      }
    });
    refreshMenu();

    armForCurrentUrl();
    notify(site.auto ? `watching ${site.name}` : `${site.name} — alt+shift+S to save`, 2500);
  })();
})();
