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

  function note(text, kind) {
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
      page_url: location.href, container: containerHint(), body: body }, function (r) {
      if (chrome.runtime.lastError || !r) { note("couldn't reach TMS", "warn"); return; }
      if (r.status === 401) { note("sign in to TMS again, then reload this page", "warn"); return; }
      if (!r.ok && !r.data) { note("TMS didn't accept it (" + (r.error || r.status) + ")", "warn"); return; }
      const d = r.data || {};
      const c = (d.containers || [])[0];
      if (c && c.eta) {
        const eta = new Date(c.eta.replace("T", " ").slice(0, 16)).toLocaleString([], { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
        note(c.container + ": " + (c.vessel || "") + " " + (c.voyage || "") + " — ETA " + eta + " saved", "ok");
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
    // Line without a reader yet: keep JSON that names the container we came for.
    const c = containerHint();
    if (c && body.toUpperCase().indexOf(c) >= 0) send("json", url, body);
  }

  window.addEventListener("message", function (ev) {
    if (ev.source !== window || !ev.data || ev.data.__tmsTracker !== "response") return;
    if (!ctx) { queued.push(ev.data); return; }
    if (ctx.line) handleResponse(ev.data.url, ev.data.body);
  });

  function watchPage() {
    // Lines whose results are built into the page: send the page text once it shows the container.
    let tries = 0;
    const timer = setInterval(function () {
      tries += 1;
      const c = containerHint();
      const text = document.body ? document.body.innerText : "";
      if (c && text.toUpperCase().indexOf(c) >= 0 && text.length > 500) {
        clearInterval(timer);
        setTimeout(function () {
          const body = ctx.line.page === "html" ? document.documentElement.outerHTML : document.body.innerText;
          send("page", location.href, body.slice(0, 2000000));
        }, 2500);
      } else if (tries > 40) clearInterval(timer);
    }, 1500);
  }

  function fillForm() {
    // Sites that can't take the number in the address: fill in their form once per Track click.
    const f = ctx.line.fill, p = ctx.pending;
    if (!f || !p || !p.container || p.filled || !new RegExp(f.url).test(location.href)) return;
    let tries = 0;
    const timer = setInterval(function () {
      tries += 1;
      const input = document.querySelector(f.input);
      if (!input) { if (tries > 20) clearInterval(timer); return; }
      clearInterval(timer);
      chrome.runtime.sendMessage({ type: "filled" });
      if (f.check) { const c = document.querySelector(f.check); if (c && !c.checked) c.click(); }
      input.focus();
      input.value = p.container;
      ["input", "change", "keyup"].forEach(function (t) { input.dispatchEvent(new Event(t, { bubbles: true })); });
      note("looking up " + p.container + "…", "info");
      const btn = f.submit && document.querySelector(f.submit);
      if (btn) setTimeout(function () { btn.click(); }, 400);
    }, 300);
  }

  chrome.runtime.sendMessage({ type: "context", host: location.host }, function (r) {
    ctx = r || { line: null };
    if (!ctx.line) return;
    if (!ctx.signedIn) { note("open TMS once so the tracker can send to it", "warn"); return; }
    queued.splice(0).forEach(function (m) { handleResponse(m.url, m.body); });
    if (ctx.line.fill) {
      if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", fillForm);
      else fillForm();
    }
    if (ctx.line.page) {
      if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", watchPage);
      else watchPage();
    }
  });
})();
