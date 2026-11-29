"""Readers for what the TMS Tracker extension captures on the steamship lines' tracking pages.

Each reader turns one capture (the JSON the line's page received, or the page's text) into one
row per container in the same shape, ready for container_tracking. A line without a reader yet
still gets its captures stored raw, so a reader can be written later from real data and re-run
over them (see reparse in tracking.py).

Event times from the lines are local to the port they happen at and carry no zone; they are kept
as naive datetimes. A reader sets "bl" (the master B/L, as on the Broker Sheet) when the response
says which shipment it is; otherwise tracking.py uses the B/L that was searched, if any.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from html.parser import HTMLParser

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


# ── ONE (ONEY) ────────────────────────────────────────────────────────────────
# Page data: POST ecomm.one-line.com/api/v2/edh/containers/track-and-trace/search
# data[]: containerNo, vesselVoyage (last leg: vesselName, inboundConsortiumVoyage), pod {code,
# locationName}, place (where the box is now: yardName, locationName), latestEvent {eventName,
# date}, cargoEvents[] {matrixId, localPortDate, trigger ACTUAL / ESTIMATED}:
#   E061 = vessel departure from port of loading, E089 = vessel arrival at port of discharge.
# Every "...Z" time from ONE is really the port's local time except cargoEvents[].date (UTC), so
# localPortDate is used. The full event list comes from another request on the page; until a
# sample of it is in, discharge is taken from latestEvent while that is the unload at POD.
# Sample: samples/one-ONEU0234026-search.json

def parse_one(body: str, kind: str) -> list[dict]:
    if kind != "json":
        raise ValueError("ONE reader needs the tracking data response, not the page")
    data = json.loads(body)
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not any(isinstance(i, dict) and "containerNo" in i for i in items):
        raise ValueError("not ONE's search response; kept for a later reader")
    rows = []
    for c in items:
        num = str(c.get("containerNo") or "").strip().upper()
        if not CONTAINER_RE.match(num):
            continue
        ev = {e.get("matrixId"): e for e in c.get("cargoEvents") or [] if isinstance(e, dict)}
        dep, arr = ev.get("E061"), ev.get("E089")
        actual = lambda e: e is not None and str(e.get("trigger") or "").upper() == "ACTUAL"
        vv = c.get("vesselVoyage") or {}
        pod = c.get("pod") or {}
        por = c.get("por") or {}
        place = c.get("place") or {}
        latest = c.get("latestEvent") or {}
        at_pod = bool(pod.get("locationName")) and place.get("locationName") == pod.get("locationName")
        unloaded = at_pod and re.search(r"unload", str(latest.get("eventName") or ""), re.I)
        voyage = vv.get("inboundConsortiumVoyage") or "".join(x for x in (vv.get("voyageNo"), vv.get("directionCode")) if x)
        booking = str(c.get("bookingNo") or "").strip().upper()
        rows.append({
            "container": num,
            "bl": "ONEY" + booking if booking else None,   # the sheet's MBOL is ONEY + booking no.
            "carrier": "ONEY",
            "status": latest.get("eventName"),
            "vessel": vv.get("vesselName"),
            "voyage": voyage or None,
            "pol": ", ".join(x for x in (por.get("locationName"), por.get("countryName")) if x) or None,
            "pod_terminal": place.get("yardName") if at_pod else None,
            "pod_locode": pod.get("code"),
            "terminal": our_terminal(place.get("yardName")) if at_pod else None,
            "atd": _ts(dep.get("localPortDate")) if actual(dep) else None,
            "eta": _ts(arr.get("localPortDate")) if arr else None,
            "eta_original": None,
            "eta_previous": None,
            "ata": _ts(arr.get("localPortDate")) if actual(arr) else None,
            "discharged_at": _ts(latest.get("date")) if unloaded else None,
            "original_vessel": None,
            "carrier_updated_at": None,
        })
    if not rows:
        raise ValueError("no containers in ONE's response")
    return rows


# ── Evergreen (EGLV) ──────────────────────────────────────────────────────────
# ShipmentLink builds results into the page (the tracker sends the page HTML after filling in the
# form). B/L search: tables with "B/L No.", "Vessel Voyage on B/L", "Estimated Date of Arrival at
# Destination : MON-DD-YYYY" (only while the box is on the water), ports, a containers table
# (Container No. ... Current Status | Date) and per box "Plan Moves : <box>" (Estimated Arrival
# Date | Location | Vessel/Voyage). Container search: only the box's latest move (Date | Container
# Moves | Location | Vessel Voyage), no B/L, no ETA. Dates have no time.
# Samples: samples/evergreen-bl-intransit.html, evergreen-bl-discharged.html, evergreen-container-search.html

class _Tables(HTMLParser):
    """Every <table> as rows of cell texts (nested tables kept separate)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._stack, self._skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "table":
            self._stack.append([])
            self.tables.append(self._stack[-1])
        elif tag == "tr" and self._stack:
            self._stack[-1].append([])
        elif tag in ("td", "th") and self._stack and self._stack[-1]:
            self._stack[-1][-1].append("")
        elif tag == "br" and self._stack and self._stack[-1] and self._stack[-1][-1]:
            self._stack[-1][-1][-1] += " "

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag == "table" and self._stack:
            self._stack.pop()

    def handle_data(self, data):
        if not self._skip and self._stack and self._stack[-1] and self._stack[-1][-1]:
            self._stack[-1][-1][-1] += data


def _tables(html: str) -> list[list[list[str]]]:
    p = _Tables()
    p.feed(html)
    out = []
    for t in p.tables:
        rows = [[re.sub(r"\s+", " ", c).strip() for c in r] for r in t]
        rows = [r for r in rows if any(r)]
        if rows:
            out.append(rows)
    return out


def _mdy(v) -> dt.datetime | None:
    m = re.search(r"\b([A-Z]{3})-(\d{1,2})-(\d{4})\b", str(v or "").upper())
    if not m:
        return None
    try:
        return dt.datetime.strptime(f"{m.group(1)}-{m.group(2)}-{m.group(3)}", "%b-%d-%Y")
    except ValueError:
        return None


def _vessel_voyage(v: str | None) -> tuple[str | None, str | None]:
    v = re.sub(r"\s*\(.*?\)\s*$", "", (v or "").strip())     # drop the Chinese name in brackets
    parts = v.split()
    if len(parts) < 2:
        return (v or None), None
    return " ".join(parts[:-1]), parts[-1]


def parse_evergreen(body: str, kind: str) -> list[dict]:
    if kind != "page" or "<table" not in body.lower():
        raise ValueError("Evergreen reader needs the ShipmentLink results page HTML")
    tables = _tables(body)
    pairs: dict[str, str] = {}                      # label -> value cells across the page
    for t in tables:
        for r in t:
            for i in range(len(r) - 1):
                k = r[i].rstrip(" :")
                if k and k not in pairs and r[i + 1]:
                    pairs[k] = r[i + 1]
    text = " ".join(" ".join(r) for t in tables for r in t)
    bl = re.sub(r"\s+", "", pairs.get("B/L No.", "")).upper() or None
    vessel, voyage = _vessel_voyage(pairs.get("Vessel Voyage on B/L"))
    m = re.search(r"Estimated Date of Arrival at Destination\s*:\s*([A-Z]{3}-\d{1,2}-\d{4})", text, re.I)
    bl_eta = _mdy(m.group(1)) if m else None
    pol, pod = pairs.get("Port of Loading"), pairs.get("Port of Discharge")
    pod_city = (pod or "").split(",")[0].strip().upper()

    plan = {}                                       # box -> (eta, vessel/voyage) from "Plan Moves : <box>"
    for t in tables:
        hm = re.match(r"Plan Moves\s*:\s*([A-Z]{4}\d{7})", t[0][0] if t[0] else "")
        if hm and len(t) >= 3 and t[1][:1] == ["Estimated Arrival Date"]:
            plan[hm.group(1)] = (_mdy(t[2][0]), t[2][2] if len(t[2]) > 2 else None)

    rows = []
    for t in tables:
        hi = next((i for i, r in enumerate(t) if r and r[0] == "Container No."), None)
        if hi is None:
            continue
        head = t[hi]
        col = lambda r, name: r[head.index(name)] if name in head and head.index(name) < len(r) else ""
        for r in t[hi + 1:]:
            m = re.match(r"\s*([A-Z]{4}\s?\d{7})\b", (r[0] if r else "").upper())   # "EMCU0170051 Smart"
            if not m:
                continue
            num = m.group(1).replace(" ", "")
            if "Current Status" in head:            # B/L search
                status, when = col(r, "Current Status"), _mdy(col(r, "Date"))
                where = status
                box_vessel, box_voyage = vessel, voyage
            else:                                   # container search
                status = " ".join(x for x in (col(r, "Container Moves"), col(r, "Location")) if x)
                when, where = _mdy(col(r, "Date")), col(r, "Location")
                box_vessel, box_voyage = _vessel_voyage(col(r, "Vessel Voyage")) if col(r, "Vessel Voyage") else (vessel, voyage)
            eta, plan_vv = plan.get(num, (None, None))
            if plan_vv:
                box_vessel, box_voyage = _vessel_voyage(plan_vv)
            discharged = bool(re.search(r"\bDischarged\b", status, re.I)) and (not pod_city or pod_city in where.upper()
                                                                               or "Current Status" not in head)
            rows.append({
                "container": num,
                "bl": bl,
                "carrier": "EGLV",
                "status": status or None,
                "vessel": box_vessel,
                "voyage": box_voyage,
                "pol": pol,
                "pod_terminal": None,              # ShipmentLink names the port, not the terminal
                "pod_locode": None,
                "terminal": None,
                "atd": None,
                "eta": eta or bl_eta,
                "eta_original": None,
                "eta_previous": None,
                "ata": None,
                "discharged_at": when if discharged else None,
                "original_vessel": None,
                "carrier_updated_at": None,
            })
    if not rows:
        raise ValueError("no containers on the ShipmentLink page")
    return rows


PARSERS = {"MAEU": parse_maersk, "ONEY": parse_one, "EGLV": parse_evergreen}
