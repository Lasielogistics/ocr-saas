"""Readers for what the TMS Tracker extension captures on the steamship lines' tracking pages.

Each reader turns one capture (the JSON the line's page received, or the page's text) into one
row per container in the same shape, ready for container_tracking. A line without a reader yet
still gets its captures stored raw, so a reader can be written later from real data and re-run
over them (see reparse in tracking.py).

Event times from the lines are local to the port they happen at and carry no zone; they are kept
as naive datetimes.
"""
from __future__ import annotations

import datetime as dt
import json
import re

CONTAINER_RE = re.compile(r"^[A-Z]{4}\d{7}$")

# Our terminal names (as on the Broker Sheet) by the words the lines use for LA/LB terminals.
TERMINALS = [
    ("APM", r"\bAPM\b|PIER 400"),
    ("ITS", r"\bITS\b|INTERNATIONAL TRANSPORTATION SERVICE"),
    ("FMS", r"\bFMS\b|FENIX"),
    ("YTI", r"\bYTI\b|YUSEN"),
    ("TRAPAC", r"TRAPAC"),
    ("EVERPORT", r"EVERPORT"),
    ("TTI", r"\bTTI\b|TOTAL TERMINALS"),
    ("PCT", r"\bPCT\b|PACIFIC CONTAINER TERMINAL"),
    ("LBCT", r"\bLBCT\b|LONG BEACH CONTAINER TERMINAL"),
    ("WBCT", r"\bWBCT\b|WEST BASIN|CHINA SHIPPING"),
    ("PIER A", r"PIER A\b|SSA MARINE"),
]


def our_terminal(name: str | None) -> str | None:
    s = (name or "").upper()
    for ours, pat in TERMINALS:
        if re.search(pat, s):
            return ours
    return None


def _ts(v) -> dt.datetime | None:
    """Carrier timestamp -> naive datetime (local to the port). None when missing or unreadable."""
    if not v:
        return None
    s = str(v).strip().replace("Z", "")
    try:
        return dt.datetime.fromisoformat(s[:19])
    except ValueError:
        return None


def _utc(v) -> dt.datetime | None:
    if not v:
        return None
    try:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


# ── Maersk (MAEU) ─────────────────────────────────────────────────────────────
# Page data: GET api.maersk.com/synergy/tracking/{container or B/L}?operator=MAEU
# containers[].locations[].events[]: activity GATE-OUT / GATE-IN / LOAD / CONTAINER DEPARTURE /
# CONTAINER ARRIVAL / DISCHARG..., event_time + event_time_type ACTUAL / EXPECTED. Arrival and
# departure events also carry vessel_name, voyage_num, event_time_original (first ETA/ETD),
# last_date_time (the previous one), is_eta_updated and original_vessel_name (when rolled).
# Sample: samples/maersk-MRSU2046178.json

def parse_maersk(body: str, kind: str) -> list[dict]:
    if kind != "json":
        raise ValueError("Maersk reader needs the tracking data response, not the page")
    data = json.loads(body)
    if not isinstance(data, dict) or "containers" not in data:
        raise ValueError("not a Maersk tracking response (no 'containers')")
    rows = []
    for c in data.get("containers") or []:
        num = str(c.get("container_num") or "").strip().upper()
        if not CONTAINER_RE.match(num):
            continue
        dest = c.get("destination") or data.get("destination") or {}
        origin = c.get("origin") or data.get("origin") or {}
        pod_code = dest.get("location_code")
        events = []
        for loc in c.get("locations") or []:
            for e in loc.get("events") or []:
                events.append((loc, e))

        def last(activity_pat, at_pod=False):
            hit = None
            for loc, e in events:
                if re.search(activity_pat, str(e.get("activity") or ""), re.I):
                    if at_pod and pod_code and (e.get("locationCode") or loc.get("location_code")) != pod_code:
                        continue
                    hit = e
            return hit

        arr = last(r"^CONTAINER ARRIVAL$", at_pod=True) or last(r"^CONTAINER ARRIVAL$")
        dep = None
        for loc, e in events:      # first departure = leaving the port of loading
            if re.search(r"^CONTAINER DEPARTURE$", str(e.get("activity") or ""), re.I):
                dep = e
                break
        disch = last(r"DISCH", at_pod=True)
        actual = lambda e: e is not None and str(e.get("event_time_type") or "").upper() == "ACTUAL"

        vessel_ev = arr or dep or {}
        vessel = vessel_ev.get("vessel_name")
        orig_vessel = vessel_ev.get("original_vessel_name")
        eta = _ts(arr.get("event_time")) if arr else _ts(c.get("eta_final_delivery"))
        rows.append({
            "container": num,
            "carrier": "MAEU",
            "status": c.get("status"),
            "vessel": vessel,
            "voyage": vessel_ev.get("voyage_num"),
            "pol": origin.get("terminal") or origin.get("city"),
            "pod_terminal": dest.get("terminal"),
            "pod_locode": pod_code,
            "terminal": our_terminal(dest.get("terminal")),
            "atd": _ts(dep.get("event_time")) if actual(dep) else None,
            "eta": eta,
            "eta_original": _ts(arr.get("event_time_original")) if arr else None,
            "eta_previous": _ts(arr.get("last_date_time")) if arr else None,
            "ata": _ts(arr.get("event_time")) if actual(arr) else None,
            "discharged_at": _ts(disch.get("event_time")) if actual(disch) else None,
            "original_vessel": orig_vessel if orig_vessel and orig_vessel != vessel else None,
            "carrier_updated_at": _utc(c.get("last_update_time") or data.get("last_update_time")),
        })
    if not rows:
        raise ValueError("no containers in the Maersk response")
    return rows


PARSERS = {"MAEU": parse_maersk}
