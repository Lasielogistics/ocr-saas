"""Driver settlement endpoints: build, adjust, finalize, pay, PDF."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from shared.auth import decode_token, get_db, require_permission
from .settlement_pdf import generate_settlement_pdf

router = APIRouter(prefix="/settlements", tags=["settlements"])


# ── Auth dependencies ───────────────────────────────────────────────

def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_settlements_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "settlements", "read"):
        raise HTTPException(status_code=403, detail="Settlements: read access denied")
    return user


def require_settlements_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "settlements", "write"):
        raise HTTPException(status_code=403, detail="Settlements: write access denied")
    return user


def require_settlements_delete(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "settlements", "delete"):
        raise HTTPException(status_code=403, detail="Settlements: delete access denied")
    return user


# ── Models ──────────────────────────────────────────────────────────

class SettlementCreate(BaseModel):
    driver_id: str
    period_start: str  # YYYY-MM-DD
    period_end: str

class AdjustmentCreate(BaseModel):
    description: str
    amount: float  # negative = deduction/advance

class StatusUpdate(BaseModel):
    status: str  # finalized|paid|open
    paid_date: Optional[str] = None
    payment_reference: Optional[str] = None


def _audit(conn, tenant_id: str, user_id: str, action: str, resource: str, resource_id: str):
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (tenant_id, user_id, action, resource, resource_id, details)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (tenant_id, user_id, action, resource, resource_id, "{}"))
    except Exception:
        pass


SETTLEMENT_SELECT = """
    SELECT s.id, s.driver_id, s.settlement_number, s.period_start, s.period_end,
           s.status, s.total_pay, s.paid_date, s.payment_reference,
           s.bank_transaction_id, s.created_at, d.name
    FROM settlements s
    JOIN drivers d ON d.id = s.driver_id
"""


def _settlement_dict(r) -> dict:
    return {
        "id": str(r[0]), "driver_id": str(r[1]), "settlement_number": r[2],
        "period_start": str(r[3]), "period_end": str(r[4]), "status": r[5],
        "total_pay": float(r[6]),
        "paid_date": str(r[7]) if r[7] else None,
        "payment_reference": r[8],
        "bank_transaction_id": str(r[9]) if r[9] else None,
        "created_at": str(r[10]), "driver_name": r[11],
    }


def _recalc_total(conn, settlement_id: str):
    cur = conn.cursor()
    cur.execute("""
        UPDATE settlements SET total_pay =
            COALESCE((SELECT SUM(pay_amount) FROM driver_loads WHERE settlement_id = %s), 0) +
            COALESCE((SELECT SUM(amount) FROM settlement_adjustments WHERE settlement_id = %s), 0)
        WHERE id = %s
    """, (settlement_id, settlement_id, settlement_id))


def _get_details(conn, settlement_id: str) -> dict:
    cur = conn.cursor()
    cur.execute("""
        SELECT dl.id, dl.work_date, dl.description, dl.pay_amount, dl.gross_amount,
               c.container_number, i.invoice_number
        FROM driver_loads dl
        LEFT JOIN containers c ON c.id = dl.container_id
        LEFT JOIN invoices i ON i.id = dl.invoice_id
        WHERE dl.settlement_id = %s ORDER BY dl.work_date
    """, (settlement_id,))
    loads = [
        {"id": str(r[0]), "work_date": str(r[1]), "description": r[2],
         "pay_amount": float(r[3]),
         "gross_amount": float(r[4]) if r[4] is not None else None,
         "container_number": r[5], "invoice_number": r[6]}
        for r in cur.fetchall()
    ]
    cur.execute("""
        SELECT id, description, amount FROM settlement_adjustments
        WHERE settlement_id = %s ORDER BY created_at
    """, (settlement_id,))
    adjustments = [{"id": str(r[0]), "description": r[1], "amount": float(r[2])}
                   for r in cur.fetchall()]
    return {"loads": loads, "adjustments": adjustments}


# ── Endpoints ───────────────────────────────────────────────────────

@router.get("")
def list_settlements(driver_id: Optional[str] = None, status: Optional[str] = None,
                     limit: int = 100, offset: int = 0,
                     user: dict = Depends(require_settlements_read)):
    conn = get_db()
    cur = conn.cursor()
    query = SETTLEMENT_SELECT + " WHERE s.tenant_id = %s"
    params = [user["tenant_id"]]
    if driver_id:
        query += " AND s.driver_id = %s"
        params.append(driver_id)
    if status:
        query += " AND s.status = %s"
        params.append(status)
    query += " ORDER BY s.settlement_number_int DESC LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = [_settlement_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.post("")
def create_settlement(data: SettlementCreate, user: dict = Depends(require_settlements_write)):
    """Create a settlement and attach every unsettled load in the period."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM drivers WHERE id = %s AND tenant_id = %s",
                (data.driver_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Driver not found")

    cur.execute("SELECT get_next_settlement_number()")
    next_num = cur.fetchone()[0]

    cur.execute("""
        INSERT INTO settlements (tenant_id, driver_id, settlement_number,
                                 settlement_number_int, period_start, period_end)
        VALUES (%s,%s,%s,%s,%s,%s)
        RETURNING id
    """, (user["tenant_id"], data.driver_id, f"SET-{next_num}", next_num,
          data.period_start, data.period_end))
    settlement_id = str(cur.fetchone()[0])

    cur.execute("""
        UPDATE driver_loads SET settlement_id = %s
        WHERE tenant_id = %s AND driver_id = %s AND settlement_id IS NULL
          AND work_date BETWEEN %s AND %s
    """, (settlement_id, user["tenant_id"], data.driver_id,
          data.period_start, data.period_end))
    attached = cur.rowcount

    _recalc_total(conn, settlement_id)
    _audit(conn, user["tenant_id"], user["sub"], "create_settlement", "settlements", settlement_id)
    conn.commit()

    cur.execute(SETTLEMENT_SELECT + " WHERE s.id = %s", (settlement_id,))
    result = _settlement_dict(cur.fetchone())
    result.update(_get_details(conn, settlement_id))
    result["loads_attached"] = attached
    conn.close()
    return result


@router.get("/{settlement_id}")
def get_settlement(settlement_id: str, user: dict = Depends(require_settlements_read)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(SETTLEMENT_SELECT + " WHERE s.id = %s AND s.tenant_id = %s",
                (settlement_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Settlement not found")
    result = _settlement_dict(row)
    result.update(_get_details(conn, settlement_id))
    conn.close()
    return result


@router.post("/{settlement_id}/adjustments")
def add_adjustment(settlement_id: str, data: AdjustmentCreate,
                   user: dict = Depends(require_settlements_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT status FROM settlements WHERE id = %s AND tenant_id = %s",
                (settlement_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Settlement not found")
    if row[0] != "open":
        conn.close()
        raise HTTPException(status_code=400, detail="Only open settlements can be adjusted")
    cur.execute("""
        INSERT INTO settlement_adjustments (settlement_id, description, amount)
        VALUES (%s,%s,%s) RETURNING id
    """, (settlement_id, data.description, data.amount))
    _recalc_total(conn, settlement_id)
    _audit(conn, user["tenant_id"], user["sub"], "add_adjustment", "settlements", settlement_id)
    conn.commit()
    cur.execute(SETTLEMENT_SELECT + " WHERE s.id = %s", (settlement_id,))
    result = _settlement_dict(cur.fetchone())
    result.update(_get_details(conn, settlement_id))
    conn.close()
    return result


@router.delete("/{settlement_id}/adjustments/{adjustment_id}")
def delete_adjustment(settlement_id: str, adjustment_id: str,
                      user: dict = Depends(require_settlements_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT status FROM settlements WHERE id = %s AND tenant_id = %s",
                (settlement_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Settlement not found")
    if row[0] != "open":
        conn.close()
        raise HTTPException(status_code=400, detail="Only open settlements can be adjusted")
    cur.execute("DELETE FROM settlement_adjustments WHERE id = %s AND settlement_id = %s",
                (adjustment_id, settlement_id))
    _recalc_total(conn, settlement_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": adjustment_id}


@router.delete("/{settlement_id}/loads/{load_id}")
def detach_load(settlement_id: str, load_id: str,
                user: dict = Depends(require_settlements_write)):
    """Remove a load from an open settlement (back to the unsettled queue)."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT status FROM settlements WHERE id = %s AND tenant_id = %s",
                (settlement_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Settlement not found")
    if row[0] != "open":
        conn.close()
        raise HTTPException(status_code=400, detail="Only open settlements can be edited")
    cur.execute("""
        UPDATE driver_loads SET settlement_id = NULL
        WHERE id = %s AND settlement_id = %s
    """, (load_id, settlement_id))
    _recalc_total(conn, settlement_id)
    conn.commit()
    conn.close()
    return {"detached": True, "id": load_id}


@router.patch("/{settlement_id}/status")
def update_status(settlement_id: str, data: StatusUpdate,
                  user: dict = Depends(require_settlements_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT status FROM settlements WHERE id = %s AND tenant_id = %s",
                (settlement_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Settlement not found")
    current = row[0]
    valid = {"open": ["finalized"], "finalized": ["paid", "open"], "paid": []}
    if data.status not in valid.get(current, []):
        conn.close()
        raise HTTPException(status_code=400,
                            detail=f"Cannot transition from {current} to {data.status}")
    if data.status == "paid":
        if not data.paid_date:
            conn.close()
            raise HTTPException(status_code=400, detail="paid_date required")
        cur.execute("""
            UPDATE settlements SET status = 'paid', paid_date = %s, payment_reference = %s
            WHERE id = %s
        """, (data.paid_date, data.payment_reference, settlement_id))
    else:
        cur.execute("UPDATE settlements SET status = %s WHERE id = %s",
                    (data.status, settlement_id))
    _audit(conn, user["tenant_id"], user["sub"], f"settlement_{data.status}",
           "settlements", settlement_id)
    conn.commit()
    cur.execute(SETTLEMENT_SELECT + " WHERE s.id = %s", (settlement_id,))
    result = _settlement_dict(cur.fetchone())
    result.update(_get_details(conn, settlement_id))
    conn.close()
    return result


@router.delete("/{settlement_id}")
def delete_settlement(settlement_id: str, user: dict = Depends(require_settlements_delete)):
    """Delete an open settlement; its loads return to the unsettled queue."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT status FROM settlements WHERE id = %s AND tenant_id = %s",
                (settlement_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Settlement not found")
    if row[0] == "paid":
        conn.close()
        raise HTTPException(status_code=400, detail="Paid settlements cannot be deleted")
    cur.execute("UPDATE driver_loads SET settlement_id = NULL WHERE settlement_id = %s",
                (settlement_id,))
    cur.execute("DELETE FROM settlements WHERE id = %s", (settlement_id,))
    _audit(conn, user["tenant_id"], user["sub"], "delete_settlement", "settlements", settlement_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": settlement_id}


@router.get("/{settlement_id}/pdf")
def settlement_pdf(settlement_id: str, user: dict = Depends(require_settlements_read)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(SETTLEMENT_SELECT + " WHERE s.id = %s AND s.tenant_id = %s",
                (settlement_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Settlement not found")
    s = _settlement_dict(row)
    s.update(_get_details(conn, settlement_id))
    conn.close()

    pdf_bytes = generate_settlement_pdf(s)
    filename = f"Settlement-{s['settlement_number']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename={filename}"}
    )
