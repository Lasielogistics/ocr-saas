/* TMS page theme — behaviour that goes with tms-theme.css (see _template.html).
 *
 *  - Any .theme-btn toggles light/dark (html[data-bs-theme], remembered as localStorage "tms-theme");
 *    an empty .theme-btn gets the sun/moon icons. The <head> snippet in _template.html applies the
 *    saved theme before first paint.
 *  - TMS.textSize(select, table, key): text size pulldown for a .tms-table
 *    (options auto | s | m | l | xl; remembered per browser under `key`).
 *  - TMS.tableTools(table, {key, resetBtn}): click a header to sort, drag a header to move its column.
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

  // ── Sortable, movable columns for a rendered .tms-table ─────────────────────────────────
  // TMS.tableTools(table, { key, resetBtn }): click a header to sort (asc -> desc -> sheet order),
  // drag a header to move its column. Works on the table as rendered: when the page redraws the
  // rows (tbody innerHTML), order and sort are re-applied. th[data-col] names a column (default:
  // its text); th.pin stays first and can't be dragged; th[data-nosort] can't sort; a cell's
  // data-sort overrides its text as the sort value. Remembered per browser under key.
  const DATE_RE = /^(\d{1,2})\/(\d{1,2})\/(\d{2,4})(?:[ ,]+(\d{1,2}):(\d{2}))?/;
  function sortValue(td) {
    const raw = (td && (td.dataset.sort != null ? td.dataset.sort : td.textContent) || "").trim();
    if (!raw || raw === "—" || raw === "-") return null;
    let m = raw.match(DATE_RE);
    if (m) { const y = +m[3] < 100 ? 2000 + +m[3] : +m[3]; return new Date(y, +m[1] - 1, +m[2], +(m[4] || 0), +(m[5] || 0)).getTime(); }
    m = raw.match(/^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2})?/);
    if (m) return new Date(m[0].replace(" ", "T")).getTime();
    const n = raw.replace(/[$,%\s]/g, "");
    if (/^-?\d+(\.\d+)?$/.test(n)) return parseFloat(n);
    return raw.toLowerCase();
  }
  function tableTools(table, opts) {
    opts = opts || {};
    const key = opts.key || ("tbl-" + (table.id || "table"));
    const thead = table.tHead, tbody = table.tBodies[0];
    if (!thead || !tbody) return null;
    table.classList.add("sortable");
    const colOf = function (th) { return th.dataset.col || th.textContent.replace(/[↑↓⋮]/g, "").trim(); };
    const ths = function () { return Array.prototype.slice.call(thead.rows[0].cells); };
    const st = { order: null, sort: null, dir: 1 };
    try { st.order = JSON.parse(localStorage.getItem(key + "-order") || "null"); } catch (e) { st.order = null; }
    try { const s = JSON.parse(localStorage.getItem(key + "-sort") || "null"); if (s) { st.sort = s.col; st.dir = s.dir; } } catch (e) {}

    ths().forEach(function (th) {
      if (!th.classList.contains("pin")) {
        th.draggable = true;
        if (!th.querySelector(".grip")) th.insertAdjacentHTML("afterbegin", '<span class="grip">⋮</span>');
      }
      if (!th.querySelector(".arr")) th.insertAdjacentHTML("beforeend", '<span class="arr"></span>');
    });

    function permute(tr, idx) {
      const cells = Array.prototype.slice.call(tr.cells);
      idx.forEach(function (i) { tr.appendChild(cells[i]); });
    }
    function applyOrder() {
      if (!st.order) return;
      const cur = ths().map(colOf);
      const pinned = ths().filter(function (t) { return t.classList.contains("pin"); }).map(colOf);
      const want = pinned.concat(st.order.filter(function (c) { return cur.indexOf(c) >= 0 && pinned.indexOf(c) < 0; }));
      cur.forEach(function (c) { if (want.indexOf(c) < 0) want.push(c); });
      const idx = want.map(function (c) { return cur.indexOf(c); });
      if (idx.every(function (v, i) { return v === i; })) return;
      permute(thead.rows[0], idx);
      Array.prototype.forEach.call(tbody.rows, function (tr) { if (tr.cells.length === idx.length) permute(tr, idx); });
    }
    function applySort() {
      ths().forEach(function (th) {
        const a = th.querySelector(".arr");
        if (a) a.textContent = st.sort && colOf(th) === st.sort ? (st.dir > 0 ? "↑" : "↓") : "";
      });
      const rows = Array.prototype.slice.call(tbody.rows);
      rows.forEach(function (tr, i) { if (tr.dataset.orig == null) tr.dataset.orig = i; });
      const ci = st.sort ? ths().map(colOf).indexOf(st.sort) : -1;
      const n = thead.rows[0].cells.length;
      const sorted = rows.slice().sort(function (a, b) {
        if (ci < 0 || a.cells.length !== n || b.cells.length !== n) return a.dataset.orig - b.dataset.orig;
        const x = sortValue(a.cells[ci]), y = sortValue(b.cells[ci]);
        if (x === null && y === null) return a.dataset.orig - b.dataset.orig;
        if (x === null) return 1;                 // blanks last, either direction
        if (y === null) return -1;
        const c = (typeof x === "number" && typeof y === "number") ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true });
        return (c || (a.dataset.orig - b.dataset.orig)) * (c ? st.dir : 1);
      });
      sorted.forEach(function (tr) { tbody.appendChild(tr); });
      if (opts.resetBtn) {
        opts.resetBtn.hidden = !st.sort;
        opts.resetBtn.innerHTML = st.sort ? "Sorted by <b>" + esc(st.sort) + "</b> " + (st.dir > 0 ? "↑" : "↓") + " · Reset" : "";
      }
    }
    let mo = null;
    function apply() {
      applyOrder(); applySort();
      if (mo) mo.takeRecords();                   // our own row moves aren't a redraw
      if (opts.onChange) opts.onChange();
    }
    function save() {
      localStorage.setItem(key + "-order", JSON.stringify(st.order));
      localStorage.setItem(key + "-sort", JSON.stringify(st.sort ? { col: st.sort, dir: st.dir } : null));
    }

    // sort: click a header
    let dragged = false;
    thead.addEventListener("click", function (ev) {
      const th = ev.target.closest("th");
      if (!th || dragged || th.hasAttribute("data-nosort")) return;
      const c = colOf(th);
      if (st.sort !== c) { st.sort = c; st.dir = 1; }
      else if (st.dir > 0) st.dir = -1;
      else st.sort = null;                        // third click: back to the sheet's order
      save(); apply();
    });
    if (opts.resetBtn) opts.resetBtn.addEventListener("click", function () { st.sort = null; save(); apply(); });

    // move: drag a header
    let from = null;
    const scroller = table.closest(".table-wrap, .scroll-area, .table-responsive") || table.parentElement;
    function clearMarks() { ths().forEach(function (t) { t.classList.remove("drop-before", "drop-after", "dragging"); }); }
    thead.addEventListener("dragstart", function (ev) {
      const th = ev.target.closest("th");
      if (!th || th.classList.contains("pin")) { ev.preventDefault(); return; }
      from = th; dragged = true; th.classList.add("dragging");
      ev.dataTransfer.effectAllowed = "move";
      try { ev.dataTransfer.setData("text/plain", colOf(th)); } catch (e) {}
    });
    thead.addEventListener("dragover", function (ev) {
      const th = ev.target.closest("th");
      if (!from || !th || th === from || th.classList.contains("pin")) return;
      ev.preventDefault();
      const r = th.getBoundingClientRect(), after = ev.clientX > r.left + r.width / 2;
      ths().forEach(function (t) { if (t !== from) t.classList.remove("drop-before", "drop-after"); });
      th.classList.add(after ? "drop-after" : "drop-before");
      const sr = scroller.getBoundingClientRect();      // scroll sideways near the edges
      if (ev.clientX > sr.right - 60) scroller.scrollLeft += 18; else if (ev.clientX < sr.left + 60) scroller.scrollLeft -= 18;
    });
    thead.addEventListener("drop", function (ev) {
      const th = ev.target.closest("th");
      if (!from || !th || th === from || th.classList.contains("pin")) return;
      ev.preventDefault();
      const after = th.classList.contains("drop-after");
      const cols = ths().map(colOf), f = colOf(from), t = colOf(th);
      cols.splice(cols.indexOf(f), 1);
      cols.splice(cols.indexOf(t) + (after ? 1 : 0), 0, f);
      st.order = cols; save(); apply();
    });
    thead.addEventListener("dragend", function () { from = null; clearMarks(); setTimeout(function () { dragged = false; }, 50); });

    // re-apply when the page redraws its rows
    mo = new MutationObserver(function () { apply(); });
    mo.observe(tbody, { childList: true });
    apply();
    return {
      apply: apply,
      reset: function () { st.order = null; st.sort = null; save(); location.reload(); },
      state: st,
    };
  }

  window.TMS = Object.assign(window.TMS || {}, { textSize: textSize, toast: toast, esc: esc, wireTheme: wireTheme, tableTools: tableTools });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", wireTheme);
  else wireTheme();
})();
