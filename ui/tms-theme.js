/* TMS page theme — behaviour that goes with tms-theme.css (see _template.html).
 *
 *  - Any .theme-btn toggles light/dark (html[data-bs-theme], remembered as localStorage "tms-theme");
 *    an empty .theme-btn gets the sun/moon icons. The <head> snippet in _template.html applies the
 *    saved theme before first paint.
 *  - TMS.textSize(select, table, key): text size pulldown for a .tms-table
 *    (options auto | s | m | l | xl; remembered per browser under `key`).
 *  - TMS.toast(message, ms): small notice at the bottom (uses #toast, or makes one).
 *  - TMS.esc(text): HTML-escape.
 */
(function () {
  const SUN = '<svg class="sun" width="16" height="16" viewBox="0 0 16 16" fill="currentColor"><path d="M8 11a3 3 0 1 1 0-6 3 3 0 0 1 0 6Zm0 1a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM8 0a.5.5 0 0 1 .5.5v2a.5.5 0 0 1-1 0v-2A.5.5 0 0 1 8 0Zm0 13a.5.5 0 0 1 .5.5v2a.5.5 0 0 1-1 0v-2A.5.5 0 0 1 8 13Zm8-5a.5.5 0 0 1-.5.5h-2a.5.5 0 0 1 0-1h2a.5.5 0 0 1 .5.5ZM3 8a.5.5 0 0 1-.5.5h-2a.5.5 0 0 1 0-1h2A.5.5 0 0 1 3 8Zm10.66-5.66a.5.5 0 0 1 0 .71l-1.42 1.41a.5.5 0 1 1-.7-.7l1.41-1.42a.5.5 0 0 1 .71 0Zm-9.2 9.2a.5.5 0 0 1 0 .7l-1.41 1.42a.5.5 0 0 1-.71-.71l1.42-1.41a.5.5 0 0 1 .7 0Zm9.2 2.12a.5.5 0 0 1-.71 0l-1.41-1.42a.5.5 0 0 1 .7-.7l1.42 1.41a.5.5 0 0 1 0 .71Zm-9.2-9.2a.5.5 0 0 1-.7 0L2.34 3.05a.5.5 0 1 1 .71-.71l1.41 1.42a.5.5 0 0 1 0 .7Z"/></svg>';
  const MOON = '<svg class="moon" width="15" height="15" viewBox="0 0 16 16" fill="currentColor"><path d="M6 .28a.77.77 0 0 1 .08.86 7.2 7.2 0 0 0-.86 3.44c0 4.02 3.28 7.28 7.32 7.28.53 0 1.04-.06 1.53-.16a.79.79 0 0 1 .81.32.73.73 0 0 1-.03.89A8.35 8.35 0 0 1 8.34 16C3.73 16 0 12.29 0 7.71 0 4.27 2.11 1.31 5.12.06A.75.75 0 0 1 6 .28Z"/></svg>';
  const SIZES = ["auto", "s", "m", "l", "xl"];

  function isDark() { return document.documentElement.getAttribute("data-bs-theme") === "dark"; }
  function titles() {
    document.querySelectorAll(".theme-btn").forEach(function (b) {
      b.title = isDark() ? "Switch to light mode" : "Switch to dark mode";
      b.setAttribute("aria-label", b.title);
    });
  }
  function wireTheme() {
    document.querySelectorAll(".theme-btn").forEach(function (b) {
      if (b.dataset.tmsWired) return;
      b.dataset.tmsWired = "1";
      if (!b.innerHTML.trim()) b.innerHTML = SUN + MOON;
      b.addEventListener("click", function () {
        const dark = !isDark();
        document.documentElement.setAttribute("data-bs-theme", dark ? "dark" : "light");
        localStorage.setItem("tms-theme", dark ? "dark" : "light");
        titles();
      });
    });
    titles();
  }

  function textSize(select, table, key) {
    if (!select || !table) return;
    let v = localStorage.getItem(key) || "auto";
    function apply() {
      if (SIZES.indexOf(v) < 0) v = "auto";
      SIZES.forEach(function (k) { table.classList.toggle("ts-" + k, k === v && k !== "auto"); });
      select.value = v;
    }
    select.addEventListener("change", function () { v = select.value; localStorage.setItem(key, v); apply(); });
    apply();
  }

  function toast(msg, ms) {
    let el = document.getElementById("toast");
    if (!el) { el = document.createElement("div"); el.id = "toast"; el.className = "toast-mini"; document.body.appendChild(el); }
    el.textContent = msg; el.classList.add("show");
    clearTimeout(toast.t); toast.t = setTimeout(function () { el.classList.remove("show"); }, ms || 1800);
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (m) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m];
    });
  }

  window.TMS = Object.assign(window.TMS || {}, { textSize: textSize, toast: toast, esc: esc, wireTheme: wireTheme });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", wireTheme);
  else wireTheme();
})();
