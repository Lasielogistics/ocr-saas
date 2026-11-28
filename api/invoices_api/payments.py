"""Payments / AR endpoints: record payments against invoices, AR aging."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from shared.auth import decode_token, get_db, require_permission

router = APIRouter(prefix="/payments", tags=["payments"])


# ── Auth dependencies ───────────────────────────────────────────────

def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_payments_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "payments", "read"):
        raise HTTPException(status_code=403, detail="Payments: read access denied")
    return user


def require_payments_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "payments", "write"):
        raise HTTPException(status_code=403, detail="Payments: write access denied")
    return user


def require_payments_delete(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "payments", "delete"):
        raise HTTPException(status_code=403, detail="Payments: delete access denied")
    return user


# ── Models ──────────────────────────────────────────────────────────

class ApplicationCreate(BaseModel):
    invoice_id: str
    amount_applied: float

class PaymentCreate(BaseModel):
    payment_date: str  # YYYY-MM-DD
    amount: float
    method: str = "check"
    client_account_id: Optional[str] = None
    reference: Optional[str] = None
    memo: Optional[str] = None
    bank_transaction_id: Optional[str] = None
    applications: list[ApplicationCreate] = []

class PaymentUpdate(BaseModel):
    payment_date: Optional[str] = None
    method: Optional[str] = None
    reference: Optional[str] = None
    memo: Optional[str] = None


# ── Helpers ─────────────────────────────────────────────────────────

def _audit(conn, tenant_id: str, user_id: str, action: str, resource: str, resource_id: str):
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (tenant_id, user_id, action, resource, resource_id, details)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (tenant_id, user_id, action, resource, resource_id, "{}"))
    except Exception:
        pass


def _payment_dict(r) -> dict:
    return {
        "id": str(r[0]),
        "client_account_id": str(r[1]) if r[1] else None,
        "payment_date": str(r[2]),
        "amount": float(r[3]),
        "method": r[4],
        "reference": r[5],
        "memo": r[6],
        "bank_transaction_id": str(r[7]) if r[7] else None,
        "created_at": str(r[8]),
        "client_name": r[9] if len(r) > 9 else None,
    }


PAYMENT_SELECT = """
    SELECT p.id, p.client_account_id, p.payment_date, p.amount, p.method,
           p.reference, p.memo, p.bank_transaction_id, p.created_at,
           c.name
    FROM payments p
    LEFT JOIN client_accounts ca ON ca.id = p.client_account_id
    LEFT JOIN clients c ON c.id = ca.client_id
"""


def _get_applications(conn, payment_id: str) -> list:
    cur = conn.cursor()
    cur.execute("""
        SELECT pa.id, pa.invoice_id, pa.amount_applied, i.invoice_number, i.status
        FROM payment_applications pa
        JOIN invoices i ON i.id = pa.invoice_id
        WHERE pa.payment_id = %s
        ORDER BY pa.created_at
    """, (payment_id,))
    return [
        {"id": str(r[0]), "invoice_id": str(r[1]), "amount_applied": float(r[2]),
         "invoice_number": r[3], "invoice_status": r[4]}
        for r in cur.fetchall()
    ]


def _refresh_invoice_status(conn, invoice_id: str, actor_email: str):
    """Recompute an invoice's status from its payment balance."""
    cur = conn.cursor()
    cur.execute("""
        SELECT i.status, b.balance_due, b.amount_paid
        FROM invoices i
        JOIN invoice_balances b ON b.invoice_id = i.id
        WHERE i.id = %s
    """, (invoice_id,))
    row = cur.fetchone()
    if not row:
        return
    status, balance_due, amount_paid = row[0], float(row[1]), float(row[2])
    if status in ("draft", "voided"):
        return  # never auto-move drafts or voided invoices

    if balance_due <= 0.005 and amount_paid > 0:
        new_status = "paid"
    elif amount_paid > 0:
        new_status = "partial"
    else:
        # payment fully removed: fall back by due date
        cur.execute("SELECT due_date < CURRENT_DATE FROM invoices WHERE id = %s", (invoice_id,))
        overdue = cur.fetchone()[0]
        new_status = "overdue" if overdue else "sent"

    if new_status != status:
        cur.execute("UPDATE invoices SET status = %s WHERE id = %s", (new_status, invoice_id))
        cur.execute("""
            INSERT INTO invoice_events (invoice_id, event_type, notes)
            VALUES (%s, %s, %s)
        """, (invoice_id, new_status, f"Payment update by {actor_email}"))


# ── AR aging (must be declared before /{payment_id}) ────────────────

@router.get("/ar-aging")
def ar_aging(user: dict = Depends(require_payments_read)):
    """Open AR bucketed by days overdue, per client account."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT ca.id, c.name, ca.account_name,
            SUM(CASE WHEN i.due_date >= CURRENT_DATE THEN b.balance_due ELSE 0 END),
            SUM(CASE WHEN CURRENT_DATE - i.due_date BETWEEN 1 AND 30 THEN b.balance_due ELSE 0 END),
            SUM(CASE WHEN CURRENT_DATE - i.due_date BETWEEN 31 AND 60 THEN b.balance_due ELSE 0 END),
            SUM(CASE WHEN CURRENT_DATE - i.due_date BETWEEN 61 AND 90 THEN b.balance_due ELSE 0 END),
            SUM(CASE WHEN CURRENT_DATE - i.due_date > 90 THEN b.balance_due ELSE 0 END),
            SUM(b.balance_due),
            COUNT(*)
        FROM invoices i
        JOIN invoice_balances b ON b.invoice_id = i.id
        LEFT JOIN client_accounts ca ON ca.id = i.client_account_id
        LEFT JOIN clients c ON c.id = ca.client_id
        WHERE i.tenant_id = %s
          AND i.status IN ('sent','partial','overdue')
          AND b.balance_due > 0
        GROUP BY ca.id, c.name, ca.account_name
        ORDER BY SUM(b.balance_due) DESC
    """, (user["tenant_id"],))
    rows = [
        {
            "client_account_id": str(r[0]) if r[0] else None,
            "client_name": r[1] or "Unassigned",
            "account_name": r[2] or "",
            "current": float(r[3]), "days_1_30": float(r[4]),
            "days_31_60": float(r[5]), "days_61_90": float(r[6]),
            "days_over_90": float(r[7]), "total": float(r[8]),
            "open_invoices": r[9],
        }
        for r in cur.fetchall()
    ]
    conn.close()
    totals = {
        "current": sum(r["current"] for r in rows),
        "days_1_30": sum(r["days_1_30"] for r in rows),
        "days_31_60": sum(r["days_31_60"] for r in rows),
        "days_61_90": sum(r["days_61_90"] for r in rows),
        "days_over_90": sum(r["days_over_90"] for r in rows),
        "total": sum(r["total"] for r in rows),
    }
    return {"rows": rows, "totals": totals}


@router.get("/open-invoices")
def open_invoices(client_account_id: Optional[str] = None,
                  user: dict = Depends(require_payments_read)):
    """Unpaid invoices with balances — feeds the Record Payment modal."""
    conn = get_db()
    cur = conn.cursor()
    query = """
        SELECT i.id, i.invoice_number, i.issue_date, i.due_date, i.status,
               b.subtotal, b.amount_paid, b.balance_due, i.client_account_id
        FROM invoices i
        JOIN invoice_balances b ON b.invoice_id = i.id
        WHERE i.tenant_id = %s
          AND i.status IN ('sent','partial','overdue')
          AND b.balance_due > 0
    """
    params = [user["tenant_id"]]
    if client_account_id:
        query += " AND i.client_account_id = %s"
        params.append(client_account_id)
    query += " ORDER BY i.due_date NULLS LAST, i.invoice_number_int"
    cur.execute(query, tuple(params))
    result = [
        {
            "id": str(r[0]), "invoice_number": r[1],
            "issue_date": str(r[2]) if r[2] else None,
            "due_date": str(r[3]) if r[3] else None,
            "status": r[4], "subtotal": float(r[5]),
            "amount_paid": float(r[6]), "balance_due": float(r[7]),
            "client_account_id": str(r[8]) if r[8] else None,
        }
        for r in cur.fetchall()
    ]
    conn.close()
    return result


# ── CRUD ────────────────────────────────────────────────────────────

@router.get("")
def list_payments(client_account_id: Optional[str] = None,
                  method: Optional[str] = None,
                  from_date: Optional[str] = None,
                  to_date: Optional[str] = None,
                  q: Optional[str] = None,
                  limit: int = 100, offset: int = 0,
                  user: dict = Depends(require_payments_read)):
    conn = get_db()
    cur = conn.cursor()
    query = PAYMENT_SELECT + " WHERE p.tenant_id = %s"
    params = [user["tenant_id"]]
    if client_account_id:
        query += " AND p.client_account_id = %s"
        params.append(client_account_id)
    if method:
        query += " AND p.method = %s"
        params.append(method)
    if from_date:
        query += " AND p.payment_date >= %s"
        params.append(from_date)
    if to_date:
        query += " AND p.payment_date <= %s"
        params.append(to_date)
    if q:
        query += " AND (p.reference ILIKE %s OR p.memo ILIKE %s OR c.name ILIKE %s)"
        params.extend([f"%{q}%"] * 3)
    query += " ORDER BY p.payment_date DESC, p.created_at DESC LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = []
    for r in cur.fetchall():
        p = _payment_dict(r)
        p["applications"] = _get_applications(conn, p["id"])
        result.append(p)
    conn.close()
    return result


@router.post("")
def create_payment(data: PaymentCreate, user: dict = Depends(require_payments_write)):
    if data.method not in ("check", "ach", "wire", "zelle", "cash", "other"):
        raise HTTPException(status_code=400, detail="Invalid payment method")
    if data.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    applied_total = sum(a.amount_applied for a in data.applications)
    if applied_total - data.amount > 0.005:
        raise HTTPException(status_code=400,
                            detail=f"Applied total ${applied_total:.2f} exceeds payment amount ${data.amount:.2f}")

    conn = get_db()
    cur = conn.cursor()

    # Validate every invoice belongs to this tenant and take balance snapshot
    for app in data.applications:
        cur.execute("""
            SELECT i.status, b.balance_due FROM invoices i
            JOIN invoice_balances b ON b.invoice_id = i.id
            WHERE i.id = %s AND i.tenant_id = %s
        """, (app.invoice_id, user["tenant_id"]))
        row = cur.fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail=f"Invoice {app.invoice_id} not found")
        if row[0] in ("draft", "voided"):
            conn.close()
            raise HTTPException(status_code=400,
                                detail=f"Cannot apply payment to a {row[0]} invoice")
        if app.amount_applied - float(row[1]) > 0.005:
            conn.close()
            raise HTTPException(status_code=400,
                                detail=f"Applying ${app.amount_applied:.2f} exceeds invoice balance ${float(row[1]):.2f}")

    cur.execute("""
        INSERT INTO payments (tenant_id, client_account_id, payment_date, amount,
                              method, reference, memo, bank_transaction_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
    """, (user["tenant_id"], data.client_account_id, data.payment_date, data.amount,
          data.method, data.reference, data.memo, data.bank_transaction_id))
    payment_id = str(cur.fetchone()[0])

    for app in data.applications:
        cur.execute("""
            INSERT INTO payment_applications (payment_id, invoice_id, amount_applied)
            VALUES (%s,%s,%s)
        """, (payment_id, app.invoice_id, app.amount_applied))
        cur.execute("""
            INSERT INTO invoice_events (invoice_id, event_type, notes)
            VALUES (%s, 'payment', %s)
        """, (app.invoice_id, f"${app.amount_applied:.2f} {data.method} payment recorded by {user['email']}"))

    for app in data.applications:
        _refresh_invoice_status(conn, app.invoice_id, user["email"])

    _audit(conn, user["tenant_id"], user["sub"], "create_payment", "payments", payment_id)
    conn.commit()

    cur.execute(PAYMENT_SELECT + " WHERE p.id = %s", (payment_id,))
    result = _payment_dict(cur.fetchone())
    result["applications"] = _get_applications(conn, payment_id)
    conn.close()
    return result


@router.get("/{payment_id}")
def get_payment(payment_id: str, user: dict = Depends(require_payments_read)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(PAYMENT_SELECT + " WHERE p.id = %s AND p.tenant_id = %s",
                (payment_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Payment not found")
    result = _payment_dict(row)
    result["applications"] = _get_applications(conn, payment_id)
    conn.close()
    return result


@router.patch("/{payment_id}")
def update_payment(payment_id: str, data: PaymentUpdate, user: dict = Depends(require_payments_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM payments WHERE id = %s AND tenant_id = %s",
                (payment_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Payment not found")

    fields, params = [], []
    for col in ("payment_date", "method", "reference", "memo"):
        val = getattr(data, col)
        if val is not None:
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(payment_id)
        cur.execute(f"UPDATE payments SET {', '.join(fields)} WHERE id = %s", tuple(params))
        _audit(conn, user["tenant_id"], user["sub"], "update_payment", "payments", payment_id)
        conn.commit()

    cur.execute(PAYMENT_SELECT + " WHERE p.id = %s", (payment_id,))
    result = _payment_dict(cur.fetchone())
    result["applications"] = _get_applications(conn, payment_id)
    conn.close()
    return result


@router.delete("/{payment_id}")
def delete_payment(payment_id: str, user: dict = Depends(require_payments_delete)):
    """Delete a payment and revert the statuses of affected invoices."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM payments WHERE id = %s AND tenant_id = %s",
                (payment_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Payment not found")

    cur.execute("SELECT DISTINCT invoice_id FROM payment_applications WHERE payment_id = %s",
                (payment_id,))
    affected = [str(r[0]) for r in cur.fetchall()]

    cur.execute("DELETE FROM payments WHERE id = %s", (payment_id,))  # cascades applications

    for inv_id in affected:
        _refresh_invoice_status(conn, inv_id, user["email"])

    _audit(conn, user["tenant_id"], user["sub"], "delete_payment", "payments", payment_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": payment_id, "affected_invoices": affected}
