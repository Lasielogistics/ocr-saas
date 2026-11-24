"""Per-container detail for the driver app, pulled from the mirrored broker sheet.

The driver's moves live in tms_main, but the operational detail a driver needs at the gate
— appointment window, PIN, size, gate code — only exists on the broker's Daily report tab,
which is mirrored into the separate `broker_sheets` database. This joins the two on the
container number so /driver/moves can hand the app one object per move.

Requires the broker sheet mirror (see server/broker-sync/).

Deployed to /data/projects/tms/api/dispatch_api/container_info.py. Copy kept here for
version control.
"""
from __future__ import annotations

import os
import re

import psycopg2

from shared.auth import DATABASE_URL

BROKER_DATABASE_URL = os.getenv(
    "BROKER_DATABASE_URL",
    DATABASE_URL.rsplit("/", 1)[0] + "/broker_sheets",
)

# ITS wants five, every other terminal wants four. Confirmed with Talha 2026-08-05.
PIN_LENGTHS = {"ITS": 5}
DEFAULT_PIN_LENGTH = 4


def pin_for(mbl: str | None, terminal: str | None) -> str | None:
    """Gate PIN: the last N of the MBL, where N depends on the terminal.

    The terminal is matched on words rather than the whole string. Today the sheet
    only ever says "ITS" (sometimes with trailing spaces, which strip handles), but a
    qualified name like "ITS Long Beach" would otherwise fall through to the default
    and hand the driver a four-digit PIN for a gate that wants five.
    """
    digits = re.sub(r"\D", "", (mbl or ""))
    if not digits:
        return None
    words = set(re.split(r"[^A-Za-z0-9]+", (terminal or "").upper()))
    n = next((v for k, v in PIN_LENGTHS.items() if k in words), DEFAULT_PIN_LENGTH)
    # A short MBL yields whatever it has rather than a misleading zero-padded value.
    return digits[-n:]


def _clean(v) -> str | None:
    s = str(v or "").strip()
    return s or None


def _appt(date_val, time_val=None) -> str | None:
    """Join a sheet date with its window, e.g. '08/03/26 17:00-18:00'."""
    d, t = _clean(date_val), _clean(time_val)
    if not d:
        return None
    return f"{d} {t}" if t else d


def fetch_container_info(container_numbers: list[str]) -> dict[str, dict]:
    """Map UPPERCASED container number -> detail dict, for the containers asked for."""
    wanted = [c.strip().upper() for c in container_numbers if c and c.strip()]
    if not wanted:
        return {}
    try:
        conn = psycopg2.connect(BROKER_DATABASE_URL)
    except Exception:
        # The mirror is a convenience; the driver's moves must load without it.
        return {}
    try:
        cur = conn.cursor()
        # Order by tab so the live Daily report wins over an older Completed row for the
        # same container — the two tabs disagree about what "Status" means.
        cur.execute(
            """
            SELECT r.data
              FROM sheet_rows r
              JOIN sheet_tabs t ON t.gid = r.gid
             WHERE upper(trim(r.data->>'CONTAINER')) = ANY(%s)
             ORDER BY t.sheet_index
            """,
            (wanted,),
        )
        rows = cur.fetchall()
    except Exception:
        return {}
    finally:
        conn.close()

    out: dict[str, dict] = {}
    for (data,) in rows:
        container = (str(data.get("CONTAINER") or "")).strip().upper()
        if not container:
            continue
        terminal = _clean(data.get("TERMINAL"))
        mbl = _clean(data.get("MBOL"))
        info = {
            "container_number": container,
            "mbl": mbl,
            "terminal": terminal,
            # On the Daily report tab "Status" holds the size/type (e.g. 40HQ); the
            # Completed tab has a real SIZE column and uses Status for lifecycle
            # ("Terminated"). Prefer SIZE so a completed container doesn't report its
            # status as its size.
            "size": _clean(data.get("SIZE")) or _clean(data.get("Status")),
            "ssl": _clean(data.get("SSL")),
            "pin": pin_for(mbl, terminal),
            # Same field serves as appointment ID or gate code depending on terminal.
            "appt_id": _clean(data.get("Pick up#")),
            "pickup_appt": _appt(data.get("Out-gate Date"), data.get("Out-gate Time")),
            "pickup_location": terminal,
            "delivery_appt": _appt(data.get("Delivery appt")),
            "delivery_location": _clean(data.get("Delivery  Location"))
                                 or _clean(data.get("Delivery Location")),
            "return_appt": _appt(data.get("In-gate Appt")),
            "return_location": _clean(data.get("Return Location")) or terminal,
            "lfd": _clean(data.get("LFD")),
            "eta": _clean(data.get("ETA")),
        }
        # Prefer the first match; a container shouldn't appear twice on the live tab.
        out.setdefault(container, info)
    return out


# Pricing stays out of anything a driver or the assistant can read.
BOARD_HIDDEN = {"LANE FEES", "EXTRA FEES", "Fee per Container", "Billed", "Base Rate",
                "Extra Fee per Container", "Total amount Invoice", "Invoice amount paid",
                "Paid Y/N", "Missing Pay", "Invoices#"}


def fetch_board(limit: int = 60) -> list[dict]:
    """Live container board (the broker's Daily report), minus anything about money.

    Feeds the assistant's context so it can answer "which containers are still at the
    port" without a dispatcher relaying it.
    """
    try:
        conn = psycopg2.connect(BROKER_DATABASE_URL)
    except Exception:
        return []
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT r.data
              FROM sheet_rows r
              JOIN sheet_tabs t ON t.gid = r.gid
             WHERE t.sheet_index = 0
             ORDER BY r.row_index
             LIMIT %s
            """,
            (max(1, min(limit, 200)),),
        )
        rows = cur.fetchall()
    except Exception:
        return []
    finally:
        conn.close()
    out = []
    for (data,) in rows:
        out.append({k: v for k, v in data.items()
                    if k not in BOARD_HIDDEN and str(v or "").strip()})
    return out


# Our own yard. Dispatch never types this, so fill it in rather than leaving the driver
# with a name and no address. Override with LASIE_YARD_ADDRESS if the yard moves.
YARD_ADDRESS = os.getenv("LASIE_YARD_ADDRESS", "320 Quay Ave, Wilmington, CA")


def _looks_like_yard(name: str) -> bool:
    n = (name or "").strip().lower()
    return "yard" in n and ("lasie" in n or n == "yard" or n.startswith("lasie"))


def enrich_stops(moves: list[dict]) -> None:
    """Give every stop a usable address so the driver can tap straight through to Maps.

    move_stops.address is almost always empty — the dispatch templates only set a
    location name — so derive one: our yard from config, the customer from the broker
    sheet's delivery address, and terminals from their name (Maps resolves those well).
    """
    for m in moves:
        ci = m.get("container_info") or {}
        for s in m.get("stops", []):
            if (s.get("address") or "").strip():
                continue
            kind = s.get("stop_type")
            name = s.get("location_name") or ""
            if kind == "yard" or _looks_like_yard(name):
                s["address"] = YARD_ADDRESS
            elif kind == "customer":
                s["address"] = ci.get("delivery_location") or name
            elif kind == "port":
                # Terminal names are searchable; a full street address would be better
                # but we don't hold one per terminal yet.
                s["address"] = f"{name} terminal" if name else None


def attach_container_info(moves: list[dict]) -> list[dict]:
    """Add a `container_info` key to each move that has a matching sheet row."""
    lookup = fetch_container_info([m.get("container_number") for m in moves])
    for m in moves:
        key = (str(m.get("container_number") or "")).strip().upper()
        m["container_info"] = lookup.get(key)
    return moves
