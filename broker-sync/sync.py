#!/usr/bin/env python3
"""One-way mirror of the broker's Google Sheet into the broker_sheets Postgres DB.

Reads every tab of the sheet (read-only) and full-refreshes sheet_tabs + sheet_rows in
one transaction. Deliberately never writes to the sheet (readonly scope). Runs from cron.

Deployed to /data/projects/broker-sync/ on the server; a copy is kept here for version
control. Config comes from config.env next to this file (not committed).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import gspread
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
import psycopg
from psycopg.types.json import Jsonb

HERE = Path(__file__).resolve().parent
SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

# Only these tabs are mirrored; any other tab in the sheet is ignored.
MIRROR_TABS = {"Daily report", "Rates", "Completed"}

# For load tabs, keep only rows whose key column is a real container number
# (ISO 6346: 4 letters + 6-7 digits). This drops the notes/status-legend/terminal
# credentials the broker keeps as loose rows inside the "Daily report" tab.
CONTAINER_RE = re.compile(r"^[A-Za-z]{4}[0-9]{6,7}$")
LOAD_TABS = {
    "Daily report": "CONTAINER",
    "Completed": "CONTAINER",
}
# Header spellings accepted for the key column (letters only, upper-cased).
KEY_ALIASES = {"CONTAINER": "CONTAINER", "CONTAINERS": "CONTAINER", "CONTAINERNO": "CONTAINER",
               "CONTAINERNUMBER": "CONTAINER", "CNTR": "CONTAINER", "CNTRNO": "CONTAINER"}


def load_config() -> dict:
    cfg: dict[str, str] = {}
    env_path = HERE / "config.env"
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        cfg[key.strip()] = val.strip()
    return cfg


def uniquify(headers: list[str]) -> list[str]:
    """Make column names unique + non-empty so they work as JSON keys, preserving order."""
    seen: dict[str, int] = {}
    out: list[str] = []
    for i, raw in enumerate(headers):
        name = (raw or "").strip() or f"Column {i + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name} ({seen[name]})"
        else:
            seen[name] = 0
        out.append(name)
    return out


def read_tabs(cfg: dict) -> list[dict]:
    # OAuth "as a user" (tms@lasielogistics.com). token.json holds the refresh token
    # plus client id/secret, so it self-refreshes; the org policy blocks SA keys, not this.
    token_path = cfg["OAUTH_TOKEN"]
    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            Path(token_path).write_text(creds.to_json())  # persist rotated access token
        else:
            raise RuntimeError("OAuth token invalid and cannot refresh; re-run the auth flow")
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(cfg["SHEET_ID"])
    tabs = []
    for ws in sh.worksheets():
        if ws.title not in MIRROR_TABS:
            continue
        values = ws.get_all_values()
        headers = uniquify(values[0]) if values else []
        key = LOAD_TABS.get(ws.title)
        if key:
            # The broker renames headers now and then ("CONTAINER" -> "Containers"); TMS
            # looks rows up by "CONTAINER", so map the variants back to that name.
            idx = next((i for i, h in enumerate(headers) if KEY_ALIASES.get(re.sub(r"[^A-Z]", "", h.upper())) == key), None)
            if idx is None:
                raise RuntimeError(f"'{ws.title}' tab has no {key} column any more (headers: {', '.join(headers[:8])})")
            headers[idx] = key
        rows = []
        for values_row in values[1:]:
            if not any((c or "").strip() for c in values_row):
                continue  # skip fully-blank rows
            data = {headers[j]: (values_row[j] if j < len(values_row) else "")
                    for j in range(len(headers))}
            rows.append(data)
        if key:
            # Keep only real load rows; this excludes embedded notes/credentials.
            rows = [d for d in rows if CONTAINER_RE.match((d.get(key) or "").strip())]
        tabs.append({
            "gid": ws.id,
            "title": ws.title,
            "sheet_index": ws.index,
            "headers": headers,
            "rows": rows,
        })
    return tabs


def write_tabs(dsn: str, tabs: list[dict]) -> None:
    gids = [t["gid"] for t in tabs]
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            # Drop tabs that no longer exist (cascades to their rows).
            if gids:
                cur.execute("DELETE FROM sheet_tabs WHERE gid <> ALL(%s)", (gids,))
            else:
                cur.execute("DELETE FROM sheet_tabs")
            for t in tabs:
                cur.execute(
                    """
                    INSERT INTO sheet_tabs
                        (gid, title, sheet_index, headers, row_count,
                         last_success, last_error, last_attempt, synced_at)
                    VALUES (%s, %s, %s, %s, %s, now(), NULL, now(), now())
                    ON CONFLICT (gid) DO UPDATE SET
                        title = EXCLUDED.title,
                        sheet_index = EXCLUDED.sheet_index,
                        headers = EXCLUDED.headers,
                        row_count = EXCLUDED.row_count,
                        last_success = now(),
                        last_error = NULL,
                        last_attempt = now(),
                        synced_at = now()
                    """,
                    (t["gid"], t["title"], t["sheet_index"],
                     Jsonb(t["headers"]), len(t["rows"])),
                )
                cur.execute("DELETE FROM sheet_rows WHERE gid = %s", (t["gid"],))
                if t["rows"]:
                    cur.executemany(
                        "INSERT INTO sheet_rows (gid, row_index, data) VALUES (%s, %s, %s)",
                        [(t["gid"], i, Jsonb(d)) for i, d in enumerate(t["rows"], start=1)],
                    )
        # committed on clean exit of the connection context


def record_failure(dsn: str, message: str) -> None:
    """Best-effort: surface the error on existing tabs so dispatch.html can show it."""
    try:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE sheet_tabs SET last_error = %s, last_attempt = now()",
                (message[:500],),
            )
    except Exception:
        pass


def claim_requests(dsn: str) -> list[int]:
    """'Sync now' requests waiting from the Broker Sheet page; this run answers them."""
    try:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("UPDATE sync_requests SET started_at = now() WHERE started_at IS NULL RETURNING id")
            return [r[0] for r in cur.fetchall()]
    except Exception:
        return []


def finish_requests(dsn: str, ids: list[int], ok: bool, message: str) -> None:
    if not ids:
        return
    try:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("UPDATE sync_requests SET done_at = now(), ok = %s, message = %s WHERE id = ANY(%s)",
                        (ok, message[:500], ids))
    except Exception:
        pass


def main() -> int:
    cfg = load_config()
    dsn = cfg["PG_DSN"]
    requests = claim_requests(dsn)
    if "--requests" in sys.argv and not requests:
        return 0   # the every-minute check: nothing asked for, stay quiet
    try:
        tabs = read_tabs(cfg)
        write_tabs(dsn, tabs)
    except Exception as exc:  # noqa: BLE001
        msg = f"{type(exc).__name__}: {exc}"
        print(f"sync failed: {msg}", file=sys.stderr)
        record_failure(dsn, msg)
        finish_requests(dsn, requests, False, msg)
        return 1
    summary = f"synced {len(tabs)} tab(s): " + ", ".join(f"{t['title']}({len(t['rows'])})" for t in tabs)
    print(summary)
    finish_requests(dsn, requests, True, summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
