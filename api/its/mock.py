"""Stand-in for the ITS API, used while ITS_MOCK is on.

Responses have the shape of the examples in docs/ITS_REST_API_Integration_Guide_v2.0.pdf. Each
container walks through a short story, one step per time it is asked about, so the watchlist has
changes to report. Which story depends on the last digit of the container number:

  0-1  arriving with a customs hold -> in the yard and available -> delivered
  2-3  available, last free day tomorrow -> demurrage owed -> delivered
  4-5  freight hold and UNABLE TO LOCATE -> hold released, located
  6-7  available throughout, dwell-fee LFD tomorrow
  8    ITS has no such container
  9    available -> exam hold added -> released

A container number starting TEST429 makes the call answer 429.
"""

import datetime as dt
import os

import db

HOLDS = ("Customs", "Freight", "Exam", "Spot", "Special", "LineFee", "PierPass", "PortFee")

_steps = {}
_gate_calls = 0


def _iso(value):
    return value.replace(microsecond=0, tzinfo=None).isoformat()


def _container(number):
    step = _steps.get(number, 0)
    _steps[number] = step + 1
    now = db.now_local()
    day = now.replace(hour=0, minute=0, second=0)
    c = {
        "unitId": 1000000 + sum(map(ord, number)),
        "containerNumber": number,
        "shippingLineScac": "ONEY",
        "shippingLineCd": "ONE",
        "containerSzTpHt": "40GP96",
        "chassisNumber": None,
        "spotNum": "K8.56.05.2",
        "firstDeliverableDtTm": _iso(now - dt.timedelta(days=2)),
        "estDischargeDateShift": None,
        "dischargedDtTm": _iso(now - dt.timedelta(days=2, hours=3)),
        "deliveredDtTm": None,
        "blNum": "MOCKBL" + number[-6:],
        "vesselName": "YM TRAVEL",
        "voyageNum": "009E",
        "truckingCoName": "LAND AIR SEA IMPORT EXPORT LOGISTICS LLC",
        "deliveryOrderRemark": None,
        "lastFreeDay": _iso(day + dt.timedelta(days=4)),
        "demurrageAmt": None,
        "demurrageLastPTD": None,
        "demurrageGTD": None,
        "examFeeAmt": None,
        "examFeeLastPTD": None,
        "dwellFeeAmt": None,
        "dwellFeeLFD": _iso(day + dt.timedelta(days=6)),
        "dwellFeeLastPTD": None,
        "dwellFeeGTD": None,
        "isContainerAvailable": True,
        "firstAvailableDtTm": _iso(now - dt.timedelta(days=2)),
        "isContainerAccessible": True,
    }
    for hold in HOLDS:
        c[f"is{hold}StatusOK"] = True
        c[hold[0].lower() + hold[1:] + "StatusNote"] = "OK"

    def hold(name, note):
        c[f"is{name}StatusOK"] = False
        c[name[0].lower() + name[1:] + "StatusNote"] = note
        c["isContainerAvailable"] = False

    def delivered():
        c.update(spotNum="DELIVERED", deliveredDtTm=_iso(now - dt.timedelta(minutes=20)),
                 isContainerAvailable=False, isContainerAccessible=False)

    story = int(number[-1]) if number[-1].isdigit() else 6
    if story in (0, 1):
        if step == 0:
            c.update(spotNum="ARRIVING", dischargedDtTm=None, firstDeliverableDtTm=None, firstAvailableDtTm=None,
                     estDischargeDateShift=f"{now:%m/%d} 1st", isContainerAccessible=False)
            hold("Customs", "CUSTOMS HOLD")
            hold("Spot", "ARRIVING")
        elif step >= 2:
            delivered()
    elif story in (2, 3):
        c["lastFreeDay"] = _iso(day + dt.timedelta(days=1))
        if step >= 1:
            c["lastFreeDay"] = _iso(day - dt.timedelta(days=1))
            c["demurrageAmt"] = 425.0
        if step >= 2:
            delivered()
    elif story in (4, 5):
        if step == 0:
            hold("Freight", "FREIGHT_HOLD")
            hold("Spot", "UNABLE TO LOCATE")
            c["isContainerAccessible"] = False
    elif story in (6, 7):
        c["dwellFeeLFD"] = _iso(day + dt.timedelta(days=1))
    elif story == 9:
        if step == 1:
            hold("Exam", "NII")
            c["examFeeAmt"] = 150.0
    return c


def _availability(body):
    refs = [r for r in (body or {}).get("refNums", "").replace(" ", ",").split(",") if r]
    if any(r.startswith("TEST429") for r in refs):
        return 429, None
    found = [_container(r) for r in refs if not r.endswith("8")]
    return (200, {"containerAvailabilities": found}) if found else (404, None)


def _gate(params):
    """Three truck visits that move one position further through the terminal on each call."""
    global _gate_calls
    call = _gate_calls
    _gate_calls += 1
    shift = dt.datetime.strptime(params["gateTransDate"], "%m/%d/%Y")
    extra = [c for c in os.getenv("ITS_MOCK_GATE_CONTAINERS", "").upper().split(",") if c]
    scac = params.get("truckingCoScac", "MOCK")
    positions = ["IN-GATE", "IN-YARD", "OUT-GATE", "EXIT"]

    def trans(n, minutes, function, container, license_num, progress, status="OK"):
        at = shift.replace(hour=7) + dt.timedelta(minutes=minutes)
        progress = max(0, min(progress, 3))
        return {
            "gateTransId": 88000 + n,
            "ticketNum": str(30500 + n),
            "gateTransDtTm": _iso(at),
            "shippingLineScac": "YMLU",
            "shippingLineCd": "YML",
            "gateTransFunctionDsc": function,
            "gateTransStatusDsc": "COMPLETE" if progress == 3 and status == "OK" else status,
            "containerNumber": container,
            "chassisNumber": "FB",
            "driverLicenseNum": license_num,
            "truckingCoScac": scac,
            "truckPositionDsc": positions[progress],
            "truckPositionDtTm": _iso(at + dt.timedelta(minutes=18 * progress)),
        }

    return 200, {"gateTransactions": [
        # A dual: empty in, full out, same driver and visit
        trans(1, 5, "EMPTY-IN", "TEMU7759669", "D7301460", call),
        trans(2, 5, "FULL-OUT", extra[0] if extra else "YMMU4136950", "D7301460", call),
        trans(3, 40, "FULL-IN", extra[1] if len(extra) > 1 else "MRKU2158149", "A9001815", call - 1),
        trans(4, 75, "FULL-OUT", "FDCU0535506", "B5550123", 0, "TROUBLE"),
    ]}


def send(method, path, params, body):
    if path == "/Account/Login":
        return 200, {"access_token": "mock-token", "token_type": "bearer", "expires_in": 2592000,
                     "userName": "mock", ".issued": "", ".expires": ""}
    if path == "/Import/ContainerAvailability":
        return _availability(body)
    if path == "/Gate/GateTransaction":
        return _gate(params or {})
    return 404, None
