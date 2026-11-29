// TMS Tracker — runs on the steamship lines' tracking pages (isolated world).
// Gets this line's rule from TMS (via background.js), filters what inject.js copied from the page,
// and forwards only the tracking data for the container you are looking at. Shows a small note
// in the corner saying what TMS got.
(function () {
  const CONTAINER = /\b([A-Z]{4}\d{7})\b/;
  let ctx = null;            // { line, pending, signedIn }
  const sent = new Set();
  const queued = [];

  function containerHint() {
    if (ctx && ctx.pending && ctx.pending.container) return ctx.pending.container;
    const m = decodeURIComponent(location.href).toUpperCase().match(CONTAINER);
    return m ? m[1] : null;
  }
  function byBl() { return !!(ctx && ctx.pending && ctx.pending.by === "bl" && ctx.pending.bl); }
  // The MBOL without its 4-letter line prefix, as the lines' search boxes want it.
  function blNumber(bl) { const m = String(bl || "").match(/^[A-Z]{4}([A-Z0-9]{8,})$/); return m ? m[1] : bl; }
  // What this page was searched for: the B/L number or the container.
  function searchKey() { return byBl() ? blNumber(ctx.pending.bl) : containerHint(); }

  function pageText() {
    if (!document.body) return "";
    const n = document.getElementById("__tms_tracker_note");
    const t = document.body.innerText;
    return n ? t.replace(n.innerText, "") : t;
  }
  function pageHtml() {
    const n = document.getElementById("__tms_tracker_note");
    const h = document.documentElement.outerHTML;
    return n ? h.replace(n.outerHTML, "") : h;
  }

  function note(text, kind) {
    // In a frame inside the line's page (COSCO's results), show the note on the page itself, where it's seen.
    if (window !== window.top) {
      try { window.top.postMessage({ __tmsTracker: "note", text: text, kind: kind }, "*"); return; } catch (e) { /* show it here */ }
    }
    let el = document.getElementById("__tms_tracker_note");
    if (!el) {
      el = document.createElement("div");
      el.id = "__tms_tracker_note";
      el.style.cssText = "position:fixed;z-index:2147483647;right:16px;bottom:16px;max-width:340px;padding:10px 14px;" +
        "border-radius:10px;font:13px/1.35 system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.25);color:#fff;";
      (document.body || document.documentElement).appendChild(el);
    }
    el.style.background = kind === "ok" ? "#0f7b4b" : kind === "warn" ? "#9a6200" : "#3b5bdb";
    el.textContent = "TMS · " + text;
    clearTimeout(note.t);
    note.t = setTimeout(function () { el.remove(); }, kind === "ok" ? 8000 : 12000);
  }

  function send(kind, url, body) {
    const key = kind + "|" + url + "|" + body.length;
    if (sent.has(key)) return;
    sent.add(key);
    chrome.runtime.sendMessage({ type: "capture", carrier: ctx.line.scac, kind: kind, source_url: url,
      page_url: location.href, container: containerHint(), bl: ctx.pending ? ctx.pending.bl : null,
      search_by: byBl() ? "bl" : "container", body: body }, function (r) {
      if (chrome.runtime.lastError || !r) { note("couldn't reach TMS", "warn"); return; }
      if (r.status === 401) { note("sign in to TMS again, then reload this page", "warn"); return; }
      if (!r.ok && !r.data) { note("TMS didn't accept it (" + (r.error || r.status) + ")", "warn"); return; }
      const d = r.data || {};
      const c = (d.containers || [])[0];
      if (c && c.eta) {
        const d0 = new Date(c.eta.replace("T", " ").slice(0, 16));
        const dateOnly = /T00:00(:00)?$/.test(c.eta);          // lines that give a date without a time
        const eta = d0.toLocaleString([], dateOnly ? { month: "numeric", day: "numeric" }
          : { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
        const n = (d.containers || []).length;
        note((byBl() ? "B/L " + blNumber(ctx.pending.bl) + (n > 1 ? " (" + n + " boxes)" : "") + ", " : "") + c.container + ": "
          + (c.vessel || "") + " " + (c.voyage || "") + " — ETA " + eta + " saved", "ok");
      } else if (d.error) {
        note("saved for later (" + d.error.split(";")[0] + ")", "info");
      } else {
        note("saved", "ok");
      }
    });
  }

  function handleResponse(url, body) {
    const line = ctx.line;
    if (line.json_url) {
      if (new RegExp(line.json_url).test(url)) send("json", url, body);
      return;
    }
    // Line without a reader yet: keep JSON that names the container / B/L we came for.
    const c = searchKey();
    if (c && body.toUpperCase().indexOf(c) >= 0) send("json", url, body);
  }

  window.addEventListener("message", function (ev) {
    // A note from the tracker running in a frame of this page: only plain text from a child frame is shown.
    if (window === window.top && ev.data && ev.data.__tmsTracker === "note" && ev.source !== window
        && typeof ev.data.text === "string" && ev.data.text.length < 300) {
      note(ev.data.text, ev.data.kind === "ok" || ev.data.kind === "warn" ? ev.data.kind : "info");
      return;
    }
    if (ev.source !== window || !ev.data || ev.data.__tmsTracker !== "response") return;
    if (!ctx) { queued.push(ev.data); return; }
    if (ctx.line) handleResponse(ev.data.url, ev.data.body);
  });

  function watchPage() {
    // Lines whose results are built into the page: send the page once it shows the number we came for.
    // Keeps watching for 15 minutes (on lines where the number is pasted by hand, the search can take a
    // while) and sends again if the page later holds clearly more (e.g. the full results after a
    // first, partial view).
    const started = Date.now();
    let sentLen = 0, pending = null;
    const timer = setInterval(function () {
      if (Date.now() - started > 15 * 60 * 1000) { clearInterval(timer); return; }
      const c = searchKey();
      const text = pageText();
      if (pending || !c || text.length < 500 || text.toUpperCase().indexOf(c) < 0) return;
      if (sentLen && text.length < sentLen * 1.3) return;
      pending = setTimeout(function () {          // let the page finish drawing
        pending = null;
        const now = pageText();
        if (now.toUpperCase().indexOf(c) < 0) return;
        sentLen = now.length;
        const body = ctx.line.page === "html" ? pageHtml() : now;
        send("page", location.href, body.slice(0, 2000000));
      }, 2500);
    }, 1500);
  }

  function pasteHint() {
    // Lines where the number has to be pasted: say so on the page (the Broker Sheet copied it).
    // Only the page itself, not frames inside it (which also run this script, for results shown in frames).
    const p = ctx.pending, f = p && (p.by === "bl" ? ctx.line.fill_bl : ctx.line.fill);
    if (!p || f || p.prefilled || window !== window.top) return;
    const n = searchKey();
    setTimeout(function () {
      const text = pageText().toUpperCase();
      // name exactly what the Broker Sheet copied (MSC wants the whole MBOL, others the number after the prefix)
      if (n && text.indexOf(n) < 0) note("paste " + (byBl() ? "B/L " : "") + (p.query || n) + " into the search box (it's copied), then search", "info");
    }, 3000);
  }

  function fillForm() {
    // Sites that can't take the number in the address: fill in their form once per Track click.
    // Rule fields: url, input, and optionally form, check (radio to click), select + select_text
    // (pick the option whose text matches), submit (selector) or submit_text (button label),
    // same_tab (open a target=_blank form's results here; Chrome blocks script-opened tabs).
    const p = ctx.pending, f = p && (p.by === "bl" ? ctx.line.fill_bl : ctx.line.fill);
    const value = p && (p.by === "bl" ? blNumber(p.bl) : p.container);
    if (!f || !value || p.filled || !new RegExp(f.url).test(location.href)) return;
    let tries = 0;
    const timer = setInterval(function () {
      tries += 1;
      const input = document.querySelector(f.input);
      if (!input) { if (tries > 20) clearInterval(timer); return; }
      clearInterval(timer);
      chrome.runtime.sendMessage({ type: "filled" });
      const form = (f.form && document.querySelector(f.form)) || input.form;
      if (f.check) { const c = document.querySelector(f.check); if (c && !c.checked) c.click(); }
      if (f.select) {
        const sel = document.querySelector(f.select);
        const opt = sel && Array.prototype.find.call(sel.options, function (o) { return new RegExp(f.select_text, "i").test(o.text); });
        if (opt && sel.value !== opt.value) { sel.value = opt.value; sel.dispatchEvent(new Event("change", { bubbles: true })); }
      }
      input.focus();
      input.value = value;
      ["input", "change", "keyup"].forEach(function (t) { input.dispatchEvent(new Event(t, { bubbles: true })); });
      note("looking up " + (p.by === "bl" ? "B/L " : "") + value + "…", "info");
      let btn = f.submit ? document.querySelector(f.submit) : null;
      if (!btn && f.submit_text) {
        const want = String(f.submit_text).trim().toLowerCase();
        btn = Array.prototype.find.call((form || document).querySelectorAll("button, input[type=button], input[type=submit], a"),
          function (b) { return String(b.value || b.textContent || "").trim().toLowerCase() === want; }) || null;
      }
      if (f.same_tab && form) form.target = "_self";
      if (btn) setTimeout(function () { btn.click(); }, 400);
      else note("filled in " + value + ", press the search button", "info");
    }, 300);
  }

  function followBl() {
    // Results lists that only link to the details: once the list shows our B/L, open its details
    // page here, once per Track click (rule "follow_bl": url, href with {b}).
    const f = ctx.line.follow_bl, p = ctx.pending;
    if (!f || !byBl() || p.followed || !new RegExp(f.url).test(location.href)) return;
    const n = blNumber(p.bl);
    let tries = 0;
    const timer = setInterval(function () {
      tries += 1;
      const text = pageText().toUpperCase();
      if (text.indexOf(n) < 0) { if (tries > 20) clearInterval(timer); return; }
      clearInterval(timer);
      chrome.runtime.sendMessage({ type: "followed" });
      note("opening B/L " + n + " details…", "info");
      setTimeout(function () { location.href = f.href.replace("{b}", encodeURIComponent(n)); }, 1500);   // the list itself isn't needed
    }, 500);
  }

  function start(r, attempt) {
    // The Track click and this page's first request race: a page that loads instantly can ask before
    // the click is recorded. With no Track click yet, ask once more shortly.
    if (r && r.line && !r.pending && attempt === 0) {
      setTimeout(function () { chrome.runtime.sendMessage({ type: "context", host: location.host }, function (r2) { start(r2, 1); }); }, 1200);
      return;
    }
    ctx = r || { line: null };
    if (!ctx.line) return;
    if (!ctx.signedIn) { note("open TMS once so the tracker can send to it", "warn"); return; }
    queued.splice(0).forEach(function (m) { handleResponse(m.url, m.body); });
    if (ctx.line.follow_bl) {
      if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", followBl);
      else followBl();
    }
    if (ctx.line.fill || ctx.line.fill_bl) {
      if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", fillForm);
      else fillForm();
    }
    pasteHint();
    if (ctx.line.page) {
      if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", watchPage);
      else watchPage();
    }
  }
  chrome.runtime.sendMessage({ type: "context", host: location.host }, function (r) { start(r, 0); });
})();
