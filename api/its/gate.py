"""Gate tracking: our trucks' moves through the ITS gate, and how long each visit took.

Tables are in api/dispatch_api/migrations/019_its_gate.sql. ITS only reports where a truck is
right now, so a worker asks every 15 minutes while the gate is open and keeps every position it
sees. A visit's turn time is the first IN-GATE to EXIT.

Nothing here changes a dispatch load. A gate move is only shown next to the load with the same
container number.
"""

import datetime as dt
import os
import threading
import time
import traceback

from psycopg2.extras import Json

import client
import db

CHECK_EVERY = max(900, int(os.getenv("ITS_GATE_SECONDS", "900")))
# The gate works two shifts; the second runs past midnight and still belongs to the day it began.
OPEN_HOUR = int(os.getenv("ITS_GATE_OPEN_HOUR", "6"))
CLOSE_HOUR = int(os.getenv("ITS_GATE_CLOSE_HOUR", "3"))

_check_now = threading.Event()
_last_run = {"at": None, "error": None, "cached": False, "sentAt": None, "date": None}


def shift_date(now=None):
    now = now or db.now_local()
    return (now - dt.timedelta(days=1)).date() if now.hour < OPEN_HOUR else now.date()


def gate_open(now=None):
    hour = (now or db.now_local()).hour
    return hour >= OPEN_HOUR or hour < CLOSE_HOUR


# ─── Checking ─────────────────────────────────────────────────────────────────

def poll(day=None):
    """Ask ITS for one shift date's gate transactions and record them."""
    day = day or shift_date()
    _last_run.update(at=dt.datetime.now(dt.timezone.utc), error=None, cached=False, sentAt=None, date=day.isoformat())
    try:
        answer = client.gate_transactions(day)
    except client.ItsError as e:
        _last_run["error"] = str(e)
        raise
    _last_run.update(cached=answer["cached"], sentAt=answer["sentAt"])

    def save(cur):
        tenant = db.tenant(cur)
        for t in answer["transactions"]:
            position_at = db.parse_dt(t.get("truckPositionDtTm"))
            cur.execute(
                """INSERT INTO its_gate_transactions
                       (tenant_id, mock, gate_trans_id, shift_date, ticket_num, trans_at, function_dsc, status_dsc,
                        container_num, chassis_num, driver_license, trucking_scac, shipping_line, position_dsc, position_at, raw)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, mock, gate_trans_id) DO UPDATE
                   SET status_dsc = EXCLUDED.status_dsc, container_num = EXCLUDED.container_num,
                       chassis_num = EXCLUDED.chassis_num, position_dsc = EXCLUDED.position_dsc,
                       position_at = EXCLUDED.position_at, raw = EXCLUDED.raw, last_seen_at = now()
                   RETURNING id""",
                (tenant, client.MOCK, str(t.get("gateTransId")), day, t.get("ticketNum"), db.parse_dt(t.get("gateTransDtTm")),
                 t.get("gateTransFunctionDsc"), t.get("gateTransStatusDsc"), (t.get("containerNumber") or "").upper() or None,
                 t.get("chassisNumber"), t.get("driverLicenseNum"), t.get("truckingCoScac"), t.get("shippingLineScac"),
                 t.get("truckPositionDsc"), position_at, Json(t)))
            transaction_id = cur.fetchone()["id"]
            if t.get("truckPositionDsc") and position_at:
                cur.execute(
                    """INSERT INTO its_gate_positions (tenant_id, transaction_id, position_dsc, position_at, status_dsc)
                       VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (tenant, transaction_id, t["truckPositionDsc"], position_at, t.get("gateTransStatusDsc")))

    db.run(save)
    return {"date": day.isoformat(), "transactions": len(answer["transactions"]), "cached": answer["cached"], "sentAt": answer["sentAt"]}


def _worker():
    print(f"[its gate] worker started, checking every {CHECK_EVERY}s while the gate is open "
          f"({OPEN_HOUR:02d}:00-{CLOSE_HOUR:02d}:00)", flush=True)
    next_at = 0
    while True:
        asked = _check_now.is_set()
        _check_now.clear()
        if asked or (time.time() >= next_at and gate_open()):
            next_at = time.time() + CHECK_EVERY
            try:
                poll()
            except client.ItsError as e:
                print(f"[its gate] check skipped: {e}", flush=True)
            except Exception:
                print(f"[its gate] check failed:\n{traceback.format_exc()}", flush=True)
        _check_now.wait(30)


def start():
    threading.Thread(target=_worker, name="its-gate", daemon=True).start()


# ─── API (called from the HTTP handler) ───────────────────────────────────────

def _visits(transactions):
    """Group a day's transactions into truck visits and time each one.

    A driver's transactions belong to one visit until the truck has exited; anything that
    starts after that exit is the next visit.
    """
    visits = []
    by_driver = {}
    for t in sorted(transactions, key=lambda t: t["at"] or ""):
        by_driver.setdefault(t["driverLicense"] or t["gateTransId"], []).append(t)
    for driver, moves in by_driver.items():
        current = None
        for t in moves:
            if current is None or (current["exitAt"] and (t["at"] or "") > current["exitAt"]):
                current = {"driverLicense": t["driverLicense"], "transactions": [], "exitAt": None}
                visits.append(current)
            current["transactions"].append(t)
            live = [m for m in current["transactions"] if m["status"] != "CANCEL"]
            exits = [p["at"] for m in live for p in m["positions"] if p["position"] == "EXIT"]
            current["exitAt"] = max(exits) if live and len(exits) >= len(live) else None

    out = []
    for v in visits:
        moves = v["transactions"]
        starts = [p["at"] for m in moves for p in m["positions"] if p["position"] == "IN-GATE"] + [m["at"] for m in moves if m["at"]]
        in_at = min(starts) if starts else None
        minutes = None
        if in_at and v["exitAt"]:
            minutes = round((dt.datetime.fromisoformat(v["exitAt"]) - dt.datetime.fromisoformat(in_at)).total_seconds() / 60)
        out.append({
            "driverLicense": v["driverLicense"],
            "inAt": in_at,
            "exitAt": v["exitAt"],
            "turnMinutes": minutes,
            "inTerminal": v["exitAt"] is None and any(m["status"] != "CANCEL" for m in moves),
            "trouble": any(m["status"] == "TROUBLE" for m in moves),
            "moves": [{"gateTransId": m["gateTransId"], "function": m["function"], "container": m["container"],
                       "status": m["status"], "position": m["position"]} for m in moves],
        })
    return sorted(out, key=lambda v: v["inAt"] or "")


def day(date=None):
    """A shift date's gate moves, positions, visits with turn times, and matching dispatch loads."""
    date = dt.date.fromisoformat(date) if isinstance(date, str) and date else (date or shift_date())

    def load(cur):
        tenant = db.tenant(cur)
        cur.execute(
            """SELECT g.*, m.id AS move_id, m.move_date, m.move_type, m.status AS move_status, m.customer_name
               FROM its_gate_transactions g
               LEFT JOIN LATERAL (
                   SELECT id, move_date, move_type, status, customer_name FROM moves
                   WHERE tenant_id = g.tenant_id AND g.container_num IS NOT NULL
                     AND upper(container_number) = g.container_num
                   ORDER BY abs(move_date - g.shift_date), created_at DESC LIMIT 1
               ) m ON true
               WHERE g.tenant_id = %s AND g.mock = %s AND g.shift_date = %s
               ORDER BY g.trans_at""", (tenant, client.MOCK, date))
        rows = cur.fetchall()
        cur.execute(
            """SELECT p.transaction_id, p.position_dsc, p.position_at FROM its_gate_positions p
               JOIN its_gate_transactions g ON g.id = p.transaction_id
               WHERE g.tenant_id = %s AND g.mock = %s AND g.shift_date = %s ORDER BY p.position_at""",
            (tenant, client.MOCK, date))
        return rows, cur.fetchall()

    rows, positions = db.run(load)
    steps = {}
    for p in positions:
        steps.setdefault(p["transaction_id"], []).append({"position": p["position_dsc"], "at": db.iso(p["position_at"])})
    transactions = [{
        "id": str(r["id"]),
        "gateTransId": r["gate_trans_id"],
        "ticket": r["ticket_num"],
        "at": db.iso(r["trans_at"]),
        "function": r["function_dsc"],
        "status": r["status_dsc"],
        "container": r["container_num"],
        "chassis": r["chassis_num"],
        "driverLicense": r["driver_license"],
        "line": r["shipping_line"],
        "position": r["position_dsc"],
        "positionAt": db.iso(r["position_at"]),
        "positions": steps.get(r["id"], []),
        "load": {"moveId": str(r["move_id"]), "moveDate": db.iso(r["move_date"]), "moveType": r["move_type"],
                 "status": r["move_status"], "customer": r["customer_name"]} if r["move_id"] else None,
    } for r in rows]
    return {
        "date": date.isoformat(),
        "shiftDate": shift_date().isoformat(),
        "gateOpen": gate_open(),
        "scac": client.scac(),
        "transactions": transactions,
        "visits": _visits(transactions),
        "checkEverySeconds": CHECK_EVERY,
        "lastRun": {"at": db.iso(_last_run["at"]), "error": _last_run["error"], "cached": _last_run["cached"],
                    "sentAt": _last_run["sentAt"], "date": _last_run["date"]},
    }


def check_now(body=None):
    date = (body or {}).get("date")
    result = poll(dt.date.fromisoformat(date) if date else None)
    return {**result, **day(result["date"])}
