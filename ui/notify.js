// Site-wide terminal alerts. Loaded on every page by sidebar.js.
//
// Polls /dispatch/terminal-alerts (APM + ITS watchlist events) and, for the categories
// switched on, shows a toast in the page and a Windows desktop notification.
//
// Several TMS tabs can be open at once. They share one cursor and one "already alerted"
// list in localStorage, so each event alerts once, in whichever tab sees it first.
//
// Suggestion c60e9236 asks for "container available"; 42686f74 asks for Windows
// notifications of APM changes generally. Each category is 'off', 'problems' (only events
// the terminal watchlist marks as needing attention) or 'all', per browser. termpoint.html
// has the settings panel.
(function () {
  if (window.__tmsNotify) return;          // never twice on one page
  window.__tmsNotify = true;

  const POLL_MS = 30000;
  const K = {
    cursor: 'tmsNotify.cursor',
    seen: 'tmsNotify.seen',
    prefs: 'tmsNotify.prefs',
  };
  const CATEGORIES = [
    { key: 'available',   label: 'Container available',            def: 'all' },
    { key: 'unavailable', label: 'Container no longer available',  def: 'all' },
    { key: 'appointment', label: 'Appointment changes',            def: 'problems' },
    { key: 'warning',     label: 'Terminal warnings',              def: 'all' },
    { key: 'lfd',         label: 'Last free day coming up',        def: 'all' },
    { key: 'hold',        label: 'Holds added / released',         def: 'all' },
    { key: 'other',       label: 'Everything else',                def: 'off' },
  ];
  const DEFAULT_PREFS = {};
  CATEGORIES.forEach(function (c) { DEFAULT_PREFS[c.key] = c.def; });
  function wants(mode, e) {
    if (mode === true || mode === 'all') return true;
    if (mode === 'problems') return e.level === 'attention';
    return false;
  }

  function token() { return localStorage.getItem('tms_token'); }
  function prefs() {
    try { return Object.assign({}, DEFAULT_PREFS, JSON.parse(localStorage.getItem(K.prefs) || '{}')); }
    catch (e) { return Object.assign({}, DEFAULT_PREFS); }
  }
  function seenList() {
    try { return JSON.parse(localStorage.getItem(K.seen) || '[]'); } catch (e) { return []; }
  }
  // Check-and-claim: true if this tab is the first to alert on the event.
  function claim(id) {
    const seen = seenList();
    if (seen.indexOf(id) !== -1) return false;
    seen.push(id);
    localStorage.setItem(K.seen, JSON.stringify(seen.slice(-300)));
    return true;
  }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (m) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m];
    });
  }

  function host() {
    let el = document.getElementById('tmsNotifyToasts');
    if (el) return el;
    const style = document.createElement('style');
    style.textContent =
      '#tmsNotifyToasts{position:fixed;right:1rem;top:1rem;z-index:1090;display:flex;flex-direction:column;gap:.5rem;max-width:360px;}'
      + '.tms-nt{background:#0f5132;color:#fff;border-radius:10px;padding:.65rem .85rem;font:500 .85rem "Segoe UI",sans-serif;'
      + 'box-shadow:0 4px 14px rgba(0,0,0,.25);cursor:pointer;animation:tmsNtIn .2s ease-out;}'
      + '.tms-nt.attention{background:#b35c00}.tms-nt.info{background:#1e2a38}'
      + '.tms-nt small{display:block;opacity:.75;font-size:.75rem;margin-top:.15rem}'
      + '@keyframes tmsNtIn{from{transform:translateY(-8px);opacity:0}to{transform:none;opacity:1}}';
    document.head.appendChild(style);
    el = document.createElement('div');
    el.id = 'tmsNotifyToasts';
    document.body.appendChild(el);
    return el;
  }

  const TITLE = {};
  CATEGORIES.forEach(function (c) { TITLE[c.key] = c.label; });
  TITLE.other = null;

  function alertOn(e) {
    const title = (TITLE[e.category] || e.terminal_label) + ' — ' + e.container;
    const t = document.createElement('div');
    t.className = 'tms-nt ' + (e.level === 'good' ? '' : e.level);
    t.innerHTML = '<strong>' + esc(title) + '</strong><small>' + esc(e.terminal_label + ': ' + e.message) + '</small>';
    t.title = 'Click to dismiss';
    t.onclick = function () { t.remove(); };
    const h = host();
    h.appendChild(t);
    while (h.children.length > 4) h.firstChild.remove();
    // Availability is the thing people wait for -- it stays until dismissed.
    if (e.category !== 'available') setTimeout(function () { t.remove(); }, 15000);

    if (window.Notification && Notification.permission === 'granted') {
      try {
        const n = new Notification(title, { body: e.terminal_label + ': ' + e.message, tag: 'tms-' + e.id });
        n.onclick = function () { window.focus(); n.close(); };
      } catch (err) { /* some browsers only allow notifications from a service worker */ }
    }
  }

  async function poll() {
    const tok = token();
    if (!tok) return;                              // not signed in (e.g. login page)
    const cursor = localStorage.getItem(K.cursor);
    let data;
    try {
      const res = await fetch('/api/dispatch/terminal-alerts' + (cursor ? '?since=' + encodeURIComponent(cursor) : ''),
                              { headers: { Authorization: 'Bearer ' + tok } });
      if (!res.ok) return;                         // 401/403: stay quiet, the page handles auth
      data = await res.json();
    } catch (e) { return; }

    const events = data.events || [];
    if (!cursor) {
      // First run in this browser: everything so far is history, not news.
      events.forEach(function (e) { claim(e.id); });
      localStorage.setItem(K.cursor, events.length ? events[0].at : data.server_time);
      return;
    }
    if (events.length && events[0].at > cursor) localStorage.setItem(K.cursor, events[0].at);
    const on = prefs();
    events.slice().reverse().forEach(function (e) {
      if (!claim(e.id)) return;
      if (wants(on[e.category], e)) alertOn(e);
    });
  }

  // Exposed for a settings UI and for testing.
  window.tmsNotify = {
    prefs: prefs,
    categories: CATEGORIES,
    setPref: function (category, mode) {
      const p = prefs();
      p[category] = mode === true ? 'all' : mode === false ? 'off' : mode;
      localStorage.setItem(K.prefs, JSON.stringify(p));
    },
    permission: function () { return window.Notification ? Notification.permission : 'unsupported'; },
    requestPermission: function () {
      return window.Notification ? Notification.requestPermission() : Promise.resolve('unsupported');
    },
    // A sample through the same path, so someone can see what an alert looks like.
    test: function () {
      alertOn({ id: 'test-' + Date.now(), category: 'available', level: 'good', container: 'TEST1234567',
                terminal_label: 'APM Terminals', message: 'This is a test notification from the TMS.' });
    },
    poll: poll,
  };

  function start() {
    if (window.Notification && Notification.permission === 'default' && token()) {
      Notification.requestPermission().catch(function () {});
    }
    poll();
    setInterval(poll, POLL_MS);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
