// TMS Tracker — background service worker. Holds your TMS sign-in, the per-line rules from TMS,
// and which container you last clicked "Track" for; posts captures to TMS.
const RULES_TTL = 10 * 60 * 1000;
const PENDING_TTL = 20 * 60 * 1000;

async function get(keys) { return chrome.storage.local.get(keys); }

async function rules() {
  const s = await get(["token", "base", "rules", "rulesAt"]);
  if (s.rules && Date.now() - (s.rulesAt || 0) < RULES_TTL) return s.rules;
  if (!s.token || !s.base) return s.rules || null;
  try {
    const r = await fetch(s.base + "/api/tracking/rules", { headers: { Authorization: "Bearer " + s.token } });
    if (!r.ok) return s.rules || null;
    const data = await r.json();
    await chrome.storage.local.set({ rules: data, rulesAt: Date.now() });
    return data;
  } catch (e) {
    return s.rules || null;
  }
}

chrome.runtime.onMessage.addListener(function (msg, sender, reply) {
  (async function () {
    if (msg.type === "token") {
      const cur = await get(["token", "base"]);
      if (msg.token && (msg.token !== cur.token || msg.base !== cur.base)) {
        await chrome.storage.local.set({ token: msg.token, base: msg.base, rulesAt: 0 });
      }
      reply({ ok: true });
    } else if (msg.type === "track") {
      // A Track click also refreshes the rules, so a change on the TMS side applies right away.
      await chrome.storage.local.set({ pending: { container: msg.container || null, bl: msg.bl || null,
        by: msg.by === "bl" ? "bl" : "container", scac: msg.scac, prefilled: !!msg.prefilled,
        query: msg.query || null, at: Date.now() }, rulesAt: 0 });
      reply({ ok: true });
    } else if (msg.type === "filled") {
      const s = await get(["pending"]);
      if (s.pending) await chrome.storage.local.set({ pending: Object.assign({}, s.pending, { filled: true }) });
      reply({ ok: true });
    } else if (msg.type === "followed") {
      const s = await get(["pending"]);
      if (s.pending) await chrome.storage.local.set({ pending: Object.assign({}, s.pending, { followed: true }) });
      reply({ ok: true });
    } else if (msg.type === "context") {
      const s = await get(["token", "pending"]);
      const r = await rules();
      const line = r ? (r.lines || []).find(function (l) { return l.hosts.indexOf(msg.host) >= 0; }) || null : null;
      let pending = s.pending && Date.now() - s.pending.at < PENDING_TTL ? s.pending : null;
      if (pending && line && pending.scac && pending.scac !== line.scac) pending = null;
      reply({ line: line, pending: pending, signedIn: !!s.token });
    } else if (msg.type === "capture") {
      const s = await get(["token", "base"]);
      if (!s.token) { reply({ ok: false, status: 401 }); return; }
      try {
        const r = await fetch(s.base + "/api/tracking/capture", {
          method: "POST",
          headers: { Authorization: "Bearer " + s.token, "Content-Type": "application/json" },
          body: JSON.stringify({ carrier: msg.carrier, kind: msg.kind, body: msg.body, container: msg.container,
                                 bl: msg.bl, search_by: msg.search_by, source_url: msg.source_url, page_url: msg.page_url }),
        });
        const data = await r.json().catch(function () { return null; });
        reply({ ok: r.ok, status: r.status, data: r.ok ? data : null, error: data && data.detail });
      } catch (e) {
        reply({ ok: false, status: 0, error: String(e) });
      }
    }
  })();
  return true;   // reply asynchronously
});

// New version installed: fetch fresh rules instead of using cached ones.
chrome.runtime.onInstalled.addListener(function () { chrome.storage.local.set({ rulesAt: 0 }); });
