#!/usr/bin/env python3
"""
Pure Python HTTP server for TERMPoint TMS Web Client
Uses only stdlib + requests (no Flask needed)
"""

import datetime
import json
import os
import re
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import requests

import autobook
import slot_history
import watchlist

# Credentials (PRODUCTION)
ADMIRAL_CONSUMER_KEY = "6hDTGeEAQIdlXMlpghyb4ETgUU7tp56m"
ADMIRAL_CLIENT_SECRET = "nrhk7tD18u4fTEDw"
APIGEE_CONSUMER_KEY = "6hDTGeEAQIdlXMlpghyb4ETgUU7tp56m"
APIGEE_CONSUMER_SECRET = "nrhk7tD18u4fTEDw"
TERMPOINT_AUTH_KEY = "0CZ44ZVYfUFTqG2svDQuPEAIDSD5MPWksRA0MiB9BT0ZwhKKDH1eaRBGuQnoQN8A"

TERMPOINT_HOST = "api.apmterminals.com"


# The IAM token lasts 15 minutes, so a login is reused for a bit less than that. Logging in on
# every request meant a page load fired several logins at once, and the terminal answers some
# of those with a 500.
AUTH_TTL = 12 * 60
_auth_lock = threading.Lock()
_auth_cache = None  # (expires_at, tokens)


def get_auth_tokens():
    """Get both IAM and Termpoint tokens, reusing a recent login"""
    global _auth_cache
    with _auth_lock:
        if _auth_cache and _auth_cache[0] > time.time():
            return _auth_cache[1]
        last_error = None
        for attempt in range(3):
            try:
                tokens = _login()
                _auth_cache = (time.time() + AUTH_TTL, tokens)
                return tokens
            except requests.HTTPError as e:
                # Only a server-side hiccup is worth another try
                if e.response is None or e.response.status_code < 500:
                    raise
                last_error = e
            except requests.ConnectionError as e:
                last_error = e
            time.sleep(1 + attempt)
        raise last_error


def invalidate_auth():
    """Forget the cached login, e.g. after the terminal rejects a token"""
    global _auth_cache
    with _auth_lock:
        _auth_cache = None


def _login():
    iam_resp = requests.post(
        # APM retired api.maersk.com/oauth2 for terminal APIs in October 2026
        f"https://{TERMPOINT_HOST}/customer-identity/oauth/v2/access_token",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Consumer-Key": APIGEE_CONSUMER_KEY,
        },
        data={
            "grant_type": "client_credentials",
            "client_id": ADMIRAL_CONSUMER_KEY,
            "client_secret": ADMIRAL_CLIENT_SECRET,
        },
        timeout=15,
    )
    iam_resp.raise_for_status()
    forgerock_token = iam_resp.json().get("access_token")

    auth_resp = requests.post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/Login/AuthenticateUser",
        headers={
            "Content-Type": "application/json",
            "Consumer-Key": APIGEE_CONSUMER_KEY,
            "Authorization": f"Bearer {forgerock_token}",
        },
        json={"authenticationKey": TERMPOINT_AUTH_KEY},
        timeout=15,
    )
    auth_resp.raise_for_status()
    auth_data = auth_resp.json()
    status_code = auth_data.get("status", {}).get("StatusCode")
    if status_code != 200:
        raise Exception(f"Auth failed: {auth_data}")
    jwt = auth_data.get("responseBody", {}).get("ResponseData", {}).get("AccessToken")
    terminal = auth_data.get("responseBody", {}).get("ResponseData", {}).get("User", {}).get(" trucking_company", "Pier 400")
    return forgerock_token, jwt, terminal


# The terminal answers some requests with a 500 when one account calls it in parallel, so
# calls go out one at a time. Lookups are retried; anything that changes an appointment is not,
# because a 500 does not prove the change was refused.
_tms_lock = threading.Lock()


def _tms_post(url, **kwargs):
    retries = 2 if "/Get" in url else 0
    with _tms_lock:
        for attempt in range(retries + 1):
            resp = requests.post(url, **kwargs)
            if not _tms_glitch(resp) or attempt == retries:
                return resp
            time.sleep(1 + attempt)


def _tms_glitch(resp):
    """A 5xx, or a 200 that carries no responseBody at all."""
    if resp.status_code >= 500:
        return True
    if resp.status_code != 200:
        return False
    try:
        ok = isinstance(resp.json().get("responseBody"), dict)
    except Exception:
        ok = False
    if not ok:
        print(f"[tms] empty answer from {resp.url}: {resp.text[:300]!r}", flush=True)
    return not ok


def _tms_headers(fr, jwt):
    return {
        "Content-Type": "application/json",
        "Consumer-Key": APIGEE_CONSUMER_KEY,
        "Authorization": f"Bearer {fr}",
        "Termpoint-JWT": f"JWT {jwt}",
    }


def _flatten_appointments(appts_raw):
    appts = []
    for entry in appts_raw or []:
        for g in entry.get("GateAppointment") or []:
            appts.append({
                "gateAppt_Id": g.get("GateAppt_Id"),
                "gateAppt_Num": g.get("GateAppt_Num"),
                "gateAppt_Dt": g.get("GateAppt_Dt", "")[:10],
                "gateApptStart_Tm": g.get("Slot_Tm", ""),
                "container_Num": g.get("Container_Num"),
                "apptType_Cd": g.get("ApptType_Cd"),
                "apptStatus_Cd": g.get("ApptStatus_Cd"),
                "driverId_Num": g.get("DriverID_Num"),
                "driver_Nm": g.get("Driver_Nm"),
                "truckPlate_Nbr": g.get("TruckPlate_Nbr"),
                "shippingLine_Cd": g.get("Line_Id"),
                "con_Cd": g.get("Con_Cd"),
            })
    return appts


# ─── Endpoints ────────────────────────────────────────────────────────────────

def handle_auth():
    fr, jwt, terminal = get_auth_tokens()
    return {"iam_token": fr, "jwt": jwt, "terminal": terminal}


def handle_slots(body):
    date = body.get("date", "")
    appt_type = body.get("type", "IP")
    container = body.get("container", "")
    fr, jwt, _ = get_auth_tokens()

    # Get container-specific time slots from GetAvailableTimeSlots
    resp = _tms_post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/GetAvailableTimeSlots",
        headers=_tms_headers(fr, jwt),
        json={
            "gateAppt_Dt": f"{date}T00:00:00",
            "apptType_Cd": appt_type,
            "gateAppt_Id": "",
            "gateApptStart_Tm": "",
            "container_Num": container,
            "cargoRef_Num": "",
            "con_Cd": "",
            "shippingLine_Cd": "",
            "reefer_Flg": "",
            "hazmat_Flg": "",
            "oD_Flg": "",
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    # An empty answer is not "no slots"; failing here keeps it out of the slot history
    if _tms_glitch(resp) or not isinstance(data["responseBody"].get("ResponseData"), dict):
        raise Exception("TERMPoint returned an empty answer, please try again")
    available_slots = data.get("responseBody", {}).get("ResponseData", {}).get("AvailableSlots", [])

    # For MD/MP: also call GetEmptyAppointmentAvailability to get per-slot counts
    counts_by_time = {}
    if appt_type in ("MD", "MP"):
        try:
            empty_resp = _tms_post(
                f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/GetEmptyAppointmentAvailability",
                headers=_tms_headers(fr, jwt),
                json={"gateAppt_Dt": date, "apptType_Cd": appt_type},
                timeout=15,
            )
            empty_data = empty_resp.json()
            empty_list = empty_data.get("responseBody", {}).get("ResponseData", [])
            if isinstance(empty_data.get("responseBody", {}).get("ResponseData"), dict):
                empty_list = empty_data.get("responseBody", {}).get("ResponseData", {}).get("RG_EmptyApptAvailability", [])
            for s in empty_list:
                counts_by_time[s.get("Slot_Tm", "")] = s.get("TotalNbrOfAvailableSlots")
        except Exception:
            pass  # fallback to no counts if this fails

    slots = []
    for s in available_slots:
        slot_time = s.get("Slot_Tm", "")
        slots.append({
            "time": slot_time,
            "id": s.get("SlotSchedule_Id", ""),
            "available": counts_by_time.get(slot_time),
        })

    terminal_info = data["responseBody"].get("TerminalInfo")
    if terminal_info is None:
        print(f"[tms] slots answer without TerminalInfo: {resp.text[:400]!r}", flush=True)
    terminal = (terminal_info or {}).get("MTO_Nm", "")
    slot_history.record(date, appt_type, container, terminal, slots, body.get("source", "manual"))

    return {
        "slots": slots,
        "terminal": terminal,
    }


def handle_appointments(body):
    from_date = body.get("from", "")
    to_date = body.get("to", "")
    fr, jwt, _ = get_auth_tokens()

    resp = _tms_post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/GetTruckerAppointments",
        headers=_tms_headers(fr, jwt),
        json={
            "gateApptStart_DtTm": f"{from_date}T00:00:00",
            "gateApptEnd_DtTm": f"{to_date}T23:00:00",
            "apptType_Cd": "",
            "truckPlate_Nbr": "",
            "apptStatus_Cd": "",
            "cargoRef_Num": "",
            "container_Num": "",
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    # The terminal sends null for either block when it has nothing to list
    body_data = data.get("responseBody") or {}
    appts_raw = (body_data.get("ResponseData") or {}).get("TruckVisitAppointment") or []
    return {
        "appointments": _flatten_appointments(appts_raw),
        "terminal": (body_data.get("TerminalInfo") or {}).get("MTO_Nm", ""),
    }


def handle_create(body):
    date = body.get("date", "")
    appt_type = body.get("type", "MD")
    time = body.get("time", "23:00")
    container = body.get("container", "")
    own_chassis = body.get("ownChassis", "Y")
    # Without a plate the terminal only holds the appointment as tentative
    truck_plate = (body.get("truckPlate") or "").strip().upper()
    position = body.get("position", 0)

    fr, jwt, _ = get_auth_tokens()

    resp = _tms_post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/PostCreateAppointment",
        headers=_tms_headers(fr, jwt),
        json=[{
            "gateApptStart_Tm": time,
            "gateAppt_Dt": f"{date}T00:00:00",
            "driverId_Num": "",
            "driverOwnChs_Flg": own_chassis,
            "truckPlate_Nbr": truck_plate,
            "cargoRef_Num": "",
            "cargoRefType_Cd": "",
            "shippingLine_Cd": "",
            "container_Num": container,
            "chassis_Num": "",
            "genset_Num": "",
            "con_Cd": "",
            "reefer_Flg": "",
            "hazmat_Flg": "",
            "oD_Flg": "",
            "vgmSubmitted_Flg": "",
            "seal1_Num": "",
            "seal2_Num": "",
            "apptType_Cd": appt_type,
            "position_On_Truck": int(position),
        }],
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    appts_raw = data.get("responseBody", {}).get("ResponseData", {}).get("TruckVisitAppointment", [])
    appts = _flatten_appointments(appts_raw)
    appt_id = appts[0].get("gateAppt_Id", "") if appts else ""
    msgs = data.get("responseBody", {}).get("UserMessages", []) or []
    # A create is answered with what was confirmed, held as tentative, or declined
    result_data = data.get("responseBody", {}).get("ResponseData") or {}
    made = (result_data.get("ConfirmedAppt") or []) + (result_data.get("TentativeAppt") or [])
    declined = result_data.get("DeclinedAppt") or []
    if not appt_id and made:
        appt_id = made[0].get("GateAppt_Id", "")
    if not appt_id:
        print(f"[tms] create answer without an appointment: {resp.text[:600]!r}", flush=True)
        if declined:
            raise Exception(declined[0].get("Status") or "The terminal declined the appointment")
    return {
        "appointmentId": appt_id,
        "appointments": appts,
        "messages": [{"no": m.get("MessageNo"), "desc": m.get("MessageDescription"), "severity": m.get("MessageSeverity")} for m in msgs],
    }


def handle_cancel(body):
    """Cancel one or more appointments by GateAppt_Id"""
    ids = body.get("gateApptIds", [])
    if not ids:
        raise Exception("gateApptIds is required (array of numbers)")
    fr, jwt, _ = get_auth_tokens()

    resp = _tms_post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/PostCancelAppointment",
        headers=_tms_headers(fr, jwt),
        json=[{"gateAppt_Id": int(id)} for id in ids],
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    msgs = data.get("responseBody", {}).get("UserMessages", [])
    watchlist.forget_appointments(ids)
    return {
        "success": True,
        "messages": [{"no": m.get("MessageNo"), "desc": m.get("MessageDescription"), "severity": m.get("MessageSeverity")} for m in msgs],
        "data": data,
    }


def handle_manage(body):
    """Update an appointment (reassign driver/truck/slot)"""
    gate_id = body.get("gateAppt_Id")
    if not gate_id:
        raise Exception("gateAppt_Id is required")
    fr, jwt, _ = get_auth_tokens()

    payload = {"gateAppt_Id": int(gate_id)}
    for field in ["driverId_Num", "truckPlate_Nbr", "driverOwnChs_Flg", "apptType_Cd"]:
        if body.get(field):
            payload[field] = body[field]
    if body.get("gateApptStart_Tm"):
        payload["gateApptStart_Tm"] = body["gateApptStart_Tm"]
    if body.get("gateAppt_Dt"):
        payload["gateAppt_Dt"] = body["gateAppt_Dt"] + "T00:00:00"

    print(f"[MANAGE] gate_id={gate_id} payload={payload}")

    resp = _tms_post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/PostManageAppointment",
        headers=_tms_headers(fr, jwt),
        json=payload,
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    print(f"[MANAGE] response={data}")
    # Like a create, a change is answered with what was confirmed, held as tentative, or declined
    result_data = data.get("responseBody", {}).get("ResponseData") or {}
    declined = result_data.get("DeclinedAppt") or []
    if declined and not (result_data.get("ConfirmedAppt") or result_data.get("TentativeAppt")):
        raise Exception(declined[0].get("Status") or "The terminal declined the change")
    appts_raw = data.get("responseBody", {}).get("ResponseData", {}).get("TruckVisitAppointment", [])
    appts = _flatten_appointments(appts_raw)
    msgs = data.get("responseBody", {}).get("UserMessages", [])
    watchlist.forget_appointments([gate_id])
    return {
        "appointments": appts,
        "messages": [{"no": m.get("MessageNo"), "desc": m.get("MessageDescription"), "severity": m.get("MessageSeverity")} for m in msgs],
    }


def handle_container_availability(body):
    """Check availability for import containers"""
    container_nums = body.get("containerNums", [])
    if not container_nums:
        raise Exception("containerNums is required (array of container numbers)")
    fr, jwt, _ = get_auth_tokens()

    resp = _tms_post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/GetContainerAvailability",
        headers=_tms_headers(fr, jwt),
        json=[{"Container_Num": c} for c in container_nums],
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    raw_containers = data.get("responseBody", {}).get("ResponseData", [])
    msgs = data.get("responseBody", {}).get("UserMessages", [])

    # Map AppointmentReady -> Available_Flg for frontend compatibility
    containers = []
    for c in raw_containers:
        c["Available_Flg"] = "Y" if c.get("AppointmentReady") == "YES" else "N"
        containers.append(c)

    return {
        "containers": containers,
        "messages": [{"no": m.get("MessageNo"), "desc": m.get("MessageDescription"), "severity": m.get("MessageSeverity")} for m in msgs],
    }


def fetch_gate_appointments(days_back=1, days_ahead=14):
    """Every appointment in a short window exactly as the terminal lists it, warnings included"""
    fr, jwt, _ = get_auth_tokens()
    today = datetime.date.today()
    resp = _tms_post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/GetTruckerAppointments",
        headers=_tms_headers(fr, jwt),
        json={
            "gateApptStart_DtTm": f"{today - datetime.timedelta(days=days_back)}T00:00:00",
            "gateApptEnd_DtTm": f"{today + datetime.timedelta(days=days_ahead)}T23:00:00",
            "apptType_Cd": "", "truckPlate_Nbr": "", "apptStatus_Cd": "", "cargoRef_Num": "", "container_Num": "",
        },
        timeout=15,
    )
    resp.raise_for_status()
    body = resp.json().get("responseBody")
    if not isinstance(body, dict):
        raise Exception("TERMPoint returned an empty answer, please try again")
    visits = (body.get("ResponseData") or {}).get("TruckVisitAppointment") or []
    return [g for visit in visits for g in visit.get("GateAppointment") or []]


def handle_container_info(body):
    """Everything the terminal will say about one container: readiness, and each live appointment in full"""
    container = (body.get("container") or "").strip().upper()
    if not container:
        raise Exception("container is required")
    fr, jwt, _ = get_auth_tokens()
    base = f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment"

    info = {"container": container, "ready": None, "reasons": [], "messages": [], "appointments": []}

    resp = _tms_post(f"{base}/GetContainerAvailability", headers=_tms_headers(fr, jwt),
                     json=[{"Container_Num": container}], timeout=15)
    resp.raise_for_status()
    avail = resp.json().get("responseBody") or {}
    info["terminal"] = (avail.get("TerminalInfo") or {}).get("MTO_Nm", "")
    for c in avail.get("ResponseData") or []:
        if (c.get("Container_Num") or "").upper() == container:
            info["ready"] = c.get("AppointmentReady")
            info["reasons"] = c.get("ContainerAvailabilityReason") or []
    info["messages"] = [m.get("MessageDescription") for m in avail.get("UserMessages") or [] if m.get("MessageDescription")]

    # The appointment list only answers for a short range, so look a fortnight either side of today
    today = datetime.date.today()
    resp = _tms_post(
        f"{base}/GetTruckerAppointments", headers=_tms_headers(fr, jwt),
        json={
            "gateApptStart_DtTm": f"{today - datetime.timedelta(days=7)}T00:00:00",
            "gateApptEnd_DtTm": f"{today + datetime.timedelta(days=14)}T23:00:00",
            "apptType_Cd": "", "truckPlate_Nbr": "", "apptStatus_Cd": "", "cargoRef_Num": "", "container_Num": "",
        },
        timeout=15,
    )
    resp.raise_for_status()
    visits = ((resp.json().get("responseBody") or {}).get("ResponseData") or {}).get("TruckVisitAppointment") or []
    for visit in visits:
        for g in visit.get("GateAppointment") or []:
            if (g.get("Container_Num") or "").upper() != container:
                continue
            appt = {
                "id": g.get("GateAppt_Id"),
                "date": (g.get("GateAppt_Dt") or "")[:10],
                "slot": g.get("Slot_Tm"),
                "status": g.get("ApptStatus_Cd"),
                "statusDesc": g.get("ApptStatus_Dsc"),
                "type": g.get("ApptType_Cd"),
                "typeDesc": g.get("ApptType_Dsc"),
                "plate": g.get("TruckPlate_Nbr"),
                "driver": g.get("Driver_Nm") or g.get("DriverID_Num"),
                "ownChassis": g.get("DriverOwnChs_Flg"),
                "cargoRef": g.get("CargoRef_Num"),
                "cargoRefType": g.get("CargoRefType_Dsc"),
                "line": g.get("Line_Id"),
                "size": g.get("Con_Cd"),
                "gate": g.get("Gate_Id"),
                "modified": g.get("Modify_DtTm"),
                "warnings": [{"no": e.get("GateApptErr_Num"), "desc": e.get("GateApptErr_Dsc"), "severity": e.get("ErrSeverity_Ind")}
                             for e in g.get("GateAppointmentErr") or []],
            }
            # The detail call adds what the list leaves out; the appointment still shows without it
            try:
                d = _tms_post(f"{base}/GetGateAppointmentDetails", headers=_tms_headers(fr, jwt),
                              json={"gateAppt_Id": str(g.get("GateAppt_Id"))}, timeout=15)
                det = ((d.json().get("responseBody") or {}).get("ResponseData")) or {}
                appt.update({
                    "chassis": det.get("Chassis_Num"),
                    "genset": det.get("Genset_Num"),
                    "hazmat": det.get("Hazmat_Flg"),
                    "reefer": det.get("Reefer_Flg"),
                    "oversize": det.get("OD_Flg"),
                    "seals": [x for x in (det.get("Seal1_Num"), det.get("Seal2_Num")) if x],
                    "available": det.get("Available_Flg"),
                })
            except Exception:
                pass
            info["appointments"].append(appt)
    info["appointments"].sort(key=lambda a: (a["status"] in ("X", "R"), a["date"], a["slot"] or ""))
    return info


def handle_empty_availability(body):
    """Get empty appointment availability (MD/MP)"""
    date = body.get("date", "")
    appt_type = body.get("type", "MD")
    if not date:
        raise Exception("date is required (yyyy-mm-dd)")
    fr, jwt, _ = get_auth_tokens()

    resp = _tms_post(
        f"https://{TERMPOINT_HOST}/termpoint-tms/api/MyAppointment/GetEmptyAppointmentAvailability",
        headers=_tms_headers(fr, jwt),
        json={
            "gateAppt_Dt": date,
            "apptType_Cd": appt_type,
        },
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    msgs = data.get("responseBody", {}).get("UserMessages", [])
    resp_data = data.get("responseBody", {}).get("ResponseData")
    print(f"[EMPTY] ResponseData type: {type(resp_data)} value: {resp_data}")
    slots = resp_data if isinstance(resp_data, list) else (resp_data.get("RG_EmptyApptAvailability", []) if resp_data else [])
    return {
        "slots": [{
            "id": s.get("ApptSlotSchedule_Id"),
            "time": s.get("Slot_Tm", ""),
            "total": s.get("TotalNbrOfSlots"),
            "appointments": s.get("TotalNbrOfAppts"),
            "available": s.get("TotalNbrOfAvailableSlots"),
        } for s in slots],
        "messages": [{"no": m.get("MessageNo"), "desc": m.get("MessageDescription"), "severity": m.get("MessageSeverity")} for m in msgs],
    }


# ─── HTTP Handler ─────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[{self.log_time()}] {args[0]}")

    def log_time(self):
        import time
        return time.strftime("%H:%M:%S")

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/" or self.path == "/termpoint_web.html" or self.path == "/termpoint.html":
            self.path = "/termpoint_web.html"
        path = urllib.parse.urlparse(self.path).path

        # Serve favicon as 1x1 transparent gif to prevent browser hanging on missing favicon
        if path == "/favicon.ico":
            favicon_path = os.path.join("/data/projects/tms/ui", "favicon.ico")
            if os.path.isfile(favicon_path):
                with open(favicon_path, "rb") as f:
                    favicon = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/x-icon")
                self.send_header("Content-Length", len(favicon))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(favicon)
                self.wfile.flush()
                return
            else:
                self.send_error(404, "favicon not found")
                return

        # Search in UI static directories
        search_dirs = [
            "/data/projects/tms/ui",
            os.path.dirname(__file__),
        ]
        body = None
        for base in search_dirs:
            candidate = os.path.join(base, path.lstrip("/"))
            if os.path.isfile(candidate):
                with open(candidate, "rb") as f:
                    body = f.read()
                break

        if body is None:
            # Proxy to nginx (port 80) for API and other requests
            try:
                proxy_req = urllib.request.Request(
                    f"http://localhost:80{path}",
                    headers={k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection")}
                )
                proxy_resp = urllib.request.urlopen(proxy_req, timeout=10)
                raw_body = proxy_resp.read()
                print(f"[PROXY] read {len(raw_body)} bytes, Content-Length={proxy_resp.headers.get('Content-Length')}", flush=True)
                body = raw_body
                # DO NOT send default headers from send_response - write directly
                self.wfile.write(f"HTTP/1.1 {proxy_resp.status} OK\r\n".encode())
                for hdr, val in proxy_resp.headers.items():
                    if hdr.lower() not in ("transfer-encoding", "connection", "server", "date"):
                        self.wfile.write(f"{hdr}: {val}\r\n".encode())
                self.wfile.write(b"X-Proxy-Host: termpoint-server\r\n")
                self.wfile.write(b"Connection: close\r\n")
                self.wfile.write(b"\r\n")
                self.wfile.write(body)
                self.wfile.flush()
                return
            except Exception as e:
                self.send_json({"error": f"Proxy error: {e}", "path": path}, 502)
                return

        ext = path.split(".")[-1]
        ctype = {"html": "text/html", "css": "text/css", "js": "application/javascript"}.get(ext, "text/plain")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_POST(self):
        content_len = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(content_len) if content_len else b"{}"
        try:
            data = json.loads(raw_body)
        except json.JSONDecodeError:
            self.send_json({"error": "Invalid JSON"}, 400)
            return

        path = urllib.parse.urlparse(self.path).path

        try:
            if path == "/auth":
                result = handle_auth()
            elif path == "/slots":
                result = handle_slots(data)
            elif path == "/appointments":
                result = handle_appointments(data)
            elif path == "/create":
                result = handle_create(data)
            elif path == "/cancel":
                result = handle_cancel(data)
            elif path == "/manage":
                result = handle_manage(data)
            elif path == "/container-availability":
                result = handle_container_availability(data)
            elif path == "/empty-availability":
                result = handle_empty_availability(data)
            elif path == "/autobook/list":
                result = autobook.list_searches(data)
            elif path == "/autobook/add":
                result = autobook.add(data)
            elif path == "/autobook/update":
                result = autobook.update(data)
            elif path == "/autobook/stop":
                result = autobook.stop(data)
            elif path == "/autobook/remove":
                result = autobook.remove(data)
            elif path == "/watchlist/list":
                result = watchlist.list_all(data)
            elif path == "/watchlist/add":
                result = watchlist.add(data)
            elif path == "/watchlist/update":
                result = watchlist.update(data)
            elif path == "/watchlist/lfd":
                result = watchlist.set_lfd(data)
            elif path == "/watchlist/remove":
                result = watchlist.remove(data)
            elif path == "/watchlist/check":
                result = watchlist.check_now(data)
            elif path == "/watchlist/seen":
                result = watchlist.mark_seen(data)
            elif path == "/watchlist/settings":
                result = watchlist.save_settings(data)
            elif path == "/watchlist/test-email":
                result = watchlist.test_email(data)
            elif path == "/container-info":
                result = handle_container_info(data)
            elif path == "/slot-history":
                result = slot_history.history(data.get("container", ""), data.get("limit"))
                result["runs"] = autobook.runs(data.get("container", ""))
            else:
                self.send_json({"error": f"Unknown endpoint: {path}"}, 404)
                return
            self.send_json(result)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (401, 403):
                invalidate_auth()
            try:
                err_data = e.response.json()
                msgs = err_data.get("responseBody", {}).get("UserMessages", [])
                error = msgs[0].get("MessageDescription", str(err_data)) if msgs else str(err_data)
            except Exception:
                error = str(e)
            self.send_json({"error": error}, 400)
        except Exception as e:
            print(f"[error] {path}: " + traceback.format_exc(), flush=True)
            self.send_json({"error": str(e)}, 500)


if __name__ == "__main__":
    print("=== TERMPoint TMS Web Server ===")
    print("Open: http://localhost:8000")
    autobook.start(handle_slots, handle_create, invalidate_auth, handle_appointments, handle_manage)
    watchlist.start(handle_container_availability, fetch_gate_appointments)
    server = ThreadingHTTPServer(("0.0.0.0", 8040), Handler)
    server.serve_forever()
