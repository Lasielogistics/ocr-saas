# TMS — notes for Claude

## UI pages: use the TMS template
Every new page in `ui/` starts from `ui/_template.html` and uses the shared theme
(`ui/tms-theme.css` + `ui/tms-theme.js`) — the Broker Sheet's look. Existing pages moved to it:
broker.html, eir.html, ocr_review.html.
- Layout: the page fills the window and never scrolls itself; one area (`.table-wrap` /
  `.scroll-area`) scrolls both ways — never a second scroll bar. Spacing scales with the screen.
- Pieces: `.page-head` (title + one-line `.sub`, actions right: `.theme-btn`, `.btn-accent`),
  `.tms-tabs`, `.kpis` / `.kpi` cards (button.kpi filters; colour via `--k`), `.sheet-card` with
  `.toolbar` (`.search`, `.tool-btn`, text-size pulldown), `.table-wrap` > `table.table.tms-table`
  (sticky header, zebra, `.pin` column, text size via `TMS.textSize`, sort + drag-to-move columns via
  `TMS.tableTools`), `.foot`; `.pill`, `.tone-*` chips, `.kv`/`.sec`,
  `.tms-drawer`, `.tms-modal`, `TMS.toast`.
- Light/dark: html `data-bs-theme`, saved as localStorage `tms-theme` (head snippet in the template).
- Page-specific CSS goes in the page's own `<style>` using the theme variables (`var(--ink)`,
  `var(--accent)`, `var(--line)`, `var(--card)`, ...), never hard-coded light-only colours.
