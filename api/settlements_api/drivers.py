"""Driver + driver-load CRUD."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from shared.auth import decode_token, get_db, require_permission

router = APIRouter(tags=["drivers"])


# ── Auth dependencies ───────────────────────────────────────────────

def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_drivers_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "drivers", "read"):
        raise HTTPException(status_code=403, detail="Drivers: read access denied")
    return user


def require_drivers_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "drivers", "write"):
        raise HTTPException(status_code=403, detail="Drivers: write access denied")
    return user


def require_drivers_delete(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "drivers", "delete"):
        raise HTTPException(status_code=403, detail="Drivers: delete access denied")
    return user


# ── Models ──────────────────────────────────────────────────────────

class DriverCreate(BaseModel):
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    pay_type: str = "flat_per_container"  # flat_per_container|percentage|per_load
    pay_rate: float = 0
    notes: Optional[str] = None
    is_active: bool = True
    driver_code: Optional[str] = None     # short ID shown on cards + map tags
    license_plate: Optional[str] = None
    photo_url: Optional[str] = None

class DriverUpdate(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    pay_type: Optional[str] = None
    pay_rate: Optional[float] = None
    notes: Optional[str] = None
    is_active: Optional[bool] = None
    driver_code: Optional[str] = None
    license_plate: Optional[str] = None
    photo_url: Optional[str] = None

class LoadCreate(BaseModel):
    driver_id: str
    work_date: str  # YYYY-MM-DD
    description: Optional[str] = None
    container_id: Optional[str] = None
    invoice_id: Optional[str] = None
    gross_amount: Optional[float] = None
    pay_amount: Optional[float] = None  # None -> computed from driver pay type

class LoadUpdate(BaseModel):
    work_date: Optional[str] = None
    description: Optional[str] = None
    container_id: Optional[str] = None
    invoice_id: Optional[str] = None
    gross_amount: Optional[float] = None
    pay_amount: Optional[float] = None


def _audit(conn, tenant_id: str, user_id: str, action: str, resource: str, resource_id: str):
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (tenant_id, user_id, action, resource, resource_id, details)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (tenant_id, user_id, action, resource, resource_id, "{}"))
    except Exception:
        pass


def _driver_dict(r) -> dict:
    d = {
        "id": str(r[0]), "name": r[1], "phone": r[2], "email": r[3],
        "pay_type": r[4], "pay_rate": float(r[5]), "is_active": r[6],
        "notes": r[7], "created_at": str(r[8]),
    }
    # Profile columns (migration 004) — appended so older SELECTs keep working.
    if len(r) > 9:
        d.update({
            "driver_code": r[9], "license_plate": r[10], "photo_url": r[11],
            "supabase_invited_at": str(r[12]) if r[12] else None,
        })
    return d


DRIVER_COLS = ("id, name, phone, email, pay_type, pay_rate, is_active, notes, created_at, "
               "driver_code, license_plate, photo_url, supabase_invited_at")


def compute_pay(pay_type: str, pay_rate: float, gross_amount: Optional[float]) -> float:
    if pay_type == "percentage":
        return round((gross_amount or 0) * pay_rate, 2)
    return round(pay_rate, 2)  # flat_per_container / per_load


# ── Drivers ─────────────────────────────────────────────────────────

@router.get("/drivers")
def list_drivers(is_active: Optional[bool] = None, q: Optional[str] = None,
                 user: dict = Depends(require_drivers_read)):
    conn = get_db()
    cur = conn.cursor()
    query = f"SELECT {DRIVER_COLS} FROM drivers WHERE tenant_id = %s"
    params = [user["tenant_id"]]
    if is_active is not None:
        query += " AND is_active = %s"
        params.append(is_active)
    if q:
        query += " AND name ILIKE %s"
        params.append(f"%{q}%")
    query += " ORDER BY name"
    cur.execute(query, tuple(params))
    result = [_driver_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.post("/drivers")
def create_driver(data: DriverCreate, user: dict = Depends(require_drivers_write)):
    if data.pay_type not in ("flat_per_container", "percentage", "per_load"):
        raise HTTPException(status_code=400, detail="Invalid pay_type")
    if data.pay_type == "percentage" and not (0 < data.pay_rate <= 1):
        raise HTTPException(status_code=400,
                            detail="Percentage pay_rate must be a fraction, e.g. 0.30 for 30%")
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM drivers WHERE tenant_id = %s AND name = %s",
                (user["tenant_id"], data.name))
    if cur.fetchone():
        conn.close()
        raise HTTPException(status_code=409, detail="A driver with that name already exists")
    cur.execute(f"""
        INSERT INTO drivers (tenant_id, name, phone, email, pay_type, pay_rate, notes, is_active,
                             driver_code, license_plate, photo_url)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING {DRIVER_COLS}
    """, (user["tenant_id"], data.name, data.phone, data.email, data.pay_type,
          data.pay_rate, data.notes, data.is_active,
          (data.driver_code or None), (data.license_plate or None), (data.photo_url or None)))
    row = cur.fetchone()
    _audit(conn, user["tenant_id"], user["sub"], "create_driver", "drivers", str(row[0]))
    conn.commit()
    result = _driver_dict(row)
    conn.close()
    return result


@router.patch("/drivers/{driver_id}")
def update_driver(driver_id: str, data: DriverUpdate, user: dict = Depends(require_drivers_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM drivers WHERE id = %s AND tenant_id = %s",
                (driver_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Driver not found")

    fields, params = [], []
    for col in ("name", "phone", "email", "pay_type", "pay_rate", "notes", "is_active",
                "driver_code", "license_plate", "photo_url"):
        val = getattr(data, col)
        if val is not None:
            # Blanking a profile field in the UI sends "" — store NULL so the unique
            # index on driver_code doesn't trip over multiple empty strings.
            if col in ("driver_code", "license_plate", "photo_url") and val == "":
                val = None
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(driver_id)
        cur.execute(f"UPDATE drivers SET {', '.join(fields)} WHERE id = %s", tuple(params))
        _audit(conn, user["tenant_id"], user["sub"], "update_driver", "drivers", driver_id)
        conn.commit()

    cur.execute(f"SELECT {DRIVER_COLS} FROM drivers WHERE id = %s", (driver_id,))
    result = _driver_dict(cur.fetchone())
    conn.close()
    return result


@router.delete("/drivers/{driver_id}")
def delete_driver(driver_id: str, user: dict = Depends(require_drivers_delete)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM drivers WHERE id = %s AND tenant_id = %s",
                (driver_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Driver not found")
    cur.execute("SELECT COUNT(*) FROM settlements WHERE driver_id = %s", (driver_id,))
    n = cur.fetchone()[0]
    if n:
        conn.close()
        raise HTTPException(status_code=400,
                            detail=f"Driver has {n} settlement(s); deactivate instead of deleting")
    cur.execute("DELETE FROM drivers WHERE id = %s", (driver_id,))
    _audit(conn, user["tenant_id"], user["sub"], "delete_driver", "drivers", driver_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": driver_id}


# ── Driver loads ────────────────────────────────────────────────────

LOAD_SELECT = """
    SELECT dl.id, dl.driver_id, dl.container_id, dl.invoice_id, dl.work_date,
           dl.description, dl.gross_amount, dl.pay_amount, dl.settlement_id,
           d.name, c.container_number, i.invoice_number
    FROM driver_loads dl
    JOIN drivers d ON d.id = dl.driver_id
    LEFT JOIN containers c ON c.id = dl.container_id
    LEFT JOIN invoices i ON i.id = dl.invoice_id
"""


def _load_dict(r) -> dict:
    return {
        "id": str(r[0]), "driver_id": str(r[1]),
        "container_id": str(r[2]) if r[2] else None,
        "invoice_id": str(r[3]) if r[3] else None,
        "work_date": str(r[4]), "description": r[5],
        "gross_amount": float(r[6]) if r[6] is not None else None,
        "pay_amount": float(r[7]),
        "settlement_id": str(r[8]) if r[8] else None,
        "driver_name": r[9], "container_number": r[10], "invoice_number": r[11],
    }


@router.get("/driver-loads")
def list_loads(driver_id: Optional[str] = None, settled: Optional[bool] = None,
               from_date: Optional[str] = None, to_date: Optional[str] = None,
               limit: int = 300, offset: int = 0,
               user: dict = Depends(require_drivers_read)):
    conn = get_db()
    cur = conn.cursor()
    query = LOAD_SELECT + " WHERE dl.tenant_id = %s"
    params = [user["tenant_id"]]
    if driver_id:
        query += " AND dl.driver_id = %s"
        params.append(driver_id)
    if settled is not None:
        query += " AND dl.settlement_id IS " + ("NOT NULL" if settled else "NULL")
    if from_date:
        query += " AND dl.work_date >= %s"
        params.append(from_date)
    if to_date:
        query += " AND dl.work_date <= %s"
        params.append(to_date)
    query += " ORDER BY dl.work_date DESC, dl.created_at DESC LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = [_load_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.post("/driver-loads")
def create_load(data: LoadCreate, user: dict = Depends(require_drivers_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT pay_type, pay_rate FROM drivers WHERE id = %s AND tenant_id = %s",
                (data.driver_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Driver not found")
    pay_type, pay_rate = row[0], float(row[1])
    pay_amount = data.pay_amount if data.pay_amount is not None else \
        compute_pay(pay_type, pay_rate, data.gross_amount)

    cur.execute("""
        INSERT INTO driver_loads (tenant_id, driver_id, container_id, invoice_id,
                                  work_date, description, gross_amount, pay_amount)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
    """, (user["tenant_id"], data.driver_id, data.container_id, data.invoice_id,
          data.work_date, data.description, data.gross_amount, pay_amount))
    load_id = str(cur.fetchone()[0])
    _audit(conn, user["tenant_id"], user["sub"], "create_driver_load", "driver_loads", load_id)
    conn.commit()
    cur.execute(LOAD_SELECT + " WHERE dl.id = %s", (load_id,))
    result = _load_dict(cur.fetchone())
    conn.close()
    return result


@router.patch("/driver-loads/{load_id}")
def update_load(load_id: str, data: LoadUpdate, user: dict = Depends(require_drivers_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT settlement_id FROM driver_loads WHERE id = %s AND tenant_id = %s",
                (load_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Load not found")
    if row[0]:
        conn.close()
        raise HTTPException(status_code=400, detail="Load is settled — remove it from the settlement first")

    fields, params = [], []
    for col in ("work_date", "description", "container_id", "invoice_id",
                "gross_amount", "pay_amount"):
        val = getattr(data, col)
        if val is not None:
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(load_id)
        cur.execute(f"UPDATE driver_loads SET {', '.join(fields)} WHERE id = %s", tuple(params))
        _audit(conn, user["tenant_id"], user["sub"], "update_driver_load", "driver_loads", load_id)
        conn.commit()

    cur.execute(LOAD_SELECT + " WHERE dl.id = %s", (load_id,))
    result = _load_dict(cur.fetchone())
    conn.close()
    return result


@router.delete("/driver-loads/{load_id}")
def delete_load(load_id: str, user: dict = Depends(require_drivers_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT settlement_id FROM driver_loads WHERE id = %s AND tenant_id = %s",
                (load_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Load not found")
    if row[0]:
        conn.close()
        raise HTTPException(status_code=400, detail="Load is settled — remove it from the settlement first")
    cur.execute("DELETE FROM driver_loads WHERE id = %s", (load_id,))
    _audit(conn, user["tenant_id"], user["sub"], "delete_driver_load", "driver_loads", load_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": load_id}
