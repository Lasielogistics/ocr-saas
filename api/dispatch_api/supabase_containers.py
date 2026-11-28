"""Talha's own container list, shaped so the dispatch board can show it beside the sheet.

The board has only ever read Erica's broker sheet -- 14 containers -- while a second list of
Talha's lives in Supabase `public.containers` and was reachable only from containers.html.
This exposes the live part of that list in the sheet's own column vocabulary, so
dispatch.html renders it through the same lifecycle logic rather than growing a second path.

Backend-owned rather than joined in the browser: container_info.py already feeds the Android
app and the assistant, so anything done here can serve all three later. The browser only ever
sees dispatch's own token; the Supabase key stays on the server.

Read-only, and it writes nothing back to Supabase.

Requires SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY, both already in the tms-api environment.

Deployed to /data/projects/tms/api/dispatch_api/supabase_containers.py and registered in
api/main.py. Copy kept here for version control.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

import httpx
from fastapi import APIRouter, Depends

from dispatch_api.dispatch import require_dispatch_read

router = APIRouter(tags=["supabase-containers"])

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

# Sheet row_index values are small; start well clear of them so a merged row can never
# collide with a sheet row in the board's identity lookups.
ROW_INDEX_BASE = 900_000

# Deliberately NOT mapped:
#
#   status  -- it is stale. Rows reading "on vessel" carry out-gate, offload and in-gate
#              dates from January plus an invoice number. Feeding it to the board's
#              'Column 8' would drive deriveStatus() to a confidently wrong lifecycle
#              stage, which is worse than the honest "Unknown" an unmapped row gets.
#              It is passed through as a detail field instead, clearly labelled.
#   Prepull, Cut Off, Chassis In/Out -- the board reads none of them.
FIELD_MAP = {
    "container_number": "CONTAINER",
    "Terminal": "TERMINAL",
    "MBL": "MBOL",
    "Shipping Line": "SSL",
    "size": "Status",            # the sheet's "Status" column is size/type, per its own UI
}

# Same, but the value is a date and the board only parses MM/DD/YY.
DATE_MAP = {
    "LFD": "LFD",
    "Vessel ETA": "ETA",
    "Out": "Actual Out-gate Date (In Yard)",
    "Offload": "Actual Delivery Date",
    "In": "In-gate date",
    "Appointment": "Out-gate Date",
}

ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def to_sheet_date(value) -> Optional[str]:
    """ISO date -> MM/DD/YY.

    parseSheetDate() in dispatch.html matches MM/DD/YY and nothing else, so an ISO date
    reaches it as null and the container silently derives as "Unknown". Converting here is
    what makes the lifecycle work at all.
    """
    s = str(value or "").strip()
    if not s:
        return None
    m = ISO_DATE.match(s)
    if not m:
        return s          # already in some other shape; let the board decide
    year, month, day = m.groups()
    return f"{int(month)}/{int(day)}/{year[2:]}"


def _customer(row: dict) -> Optional[str]:
    """The board splits "Name - address" to get the customer, so hand it that shape."""
    name = (row.get("customer") or row.get("Company") or "").strip()
    where = (row.get("dropoff") or "").strip()
    if name and where:
        return f"{name} - {where}"
    return name or where or None


def to_sheet_row(row: dict, index: int) -> dict:
    """Returns the sheet's own envelope -- {row_index, data} -- not a flat dict.

    decorate() in dispatch.html reads raw.data, so a flat row would throw on every
    container. Matching the envelope is what lets both sources share one code path.
    """
    out = {}
    for src, dest in FIELD_MAP.items():
        value = row.get(src)
        if value not in (None, ""):
            out[dest] = value
    for src, dest in DATE_MAP.items():
        value = to_sheet_date(row.get(src))
        if value:
            out[dest] = value
    customer = _customer(row)
    if customer:
        out["Delivery  Location"] = customer
    # Kept visible but out of the lifecycle -- see the note on FIELD_MAP.
    if row.get("status"):
        out["_supabase_status"] = row["status"]
    if row.get("Chassis"):
        out["_chassis"] = row["Chassis"]
    return {"row_index": ROW_INDEX_BASE + index, "data": out, "_source": "supabase"}


@router.get("/dispatch/supabase-containers")
def list_supabase_containers(include_returned: bool = False,
                             user: dict = Depends(require_dispatch_read)):
    """Containers from Talha's list that are still out.

    "Still out" is `In IS NULL` -- no in-gate date. That is the one liveness signal the data
    actually supports: the `status` column says "on vessel" for loads finished in January, so
    filtering on it would drop live work and keep dead work.
    """
    if not SUPABASE_URL or not SERVICE_KEY:
        logging.warning("supabase containers: SUPABASE_URL/SERVICE_ROLE_KEY not configured")
        return {"rows": [], "configured": False, "count": 0}

    params = {"select": "*", "order": "created_at.desc", "limit": "500"}
    if not include_returned:
        params["In"] = "is.null"
    try:
        resp = httpx.get(
            f"{SUPABASE_URL}/rest/v1/containers",
            params=params,
            headers={"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"},
            timeout=20,
        )
        resp.raise_for_status()
        raw = resp.json()
    except Exception as exc:
        # The board must still render the sheet if Supabase is unreachable.
        logging.exception("supabase containers fetch failed")
        return {"rows": [], "configured": True, "count": 0, "error": str(exc)}

    rows = [to_sheet_row(r, i) for i, r in enumerate(raw)]
    rows = [r for r in rows if r["data"].get("CONTAINER")]
    return {"rows": rows, "configured": True, "count": len(rows)}
