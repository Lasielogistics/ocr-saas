"""Bills / expenses (AP) endpoints."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from shared.auth import decode_token, get_db, require_permission

router = APIRouter(prefix="/bills", tags=["bills"])


# ── Auth dependencies ───────────────────────────────────────────────

def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_expenses_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "expenses", "read"):
        raise HTTPException(status_code=403, detail="Expenses: read access denied")
    return user


def require_expenses_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "expenses", "write"):
        raise HTTPException(status_code=403, detail="Expenses: write access denied")
    return user


def require_expenses_delete(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "expenses", "delete"):
        raise HTTPException(status_code=403, detail="Expenses: delete access denied")
    return user


# ── Models ──────────────────────────────────────────────────────────

class BillCreate(BaseModel):
    bill_date: str  # YYYY-MM-DD
    amount: float
    bill_type: str = "expense"  # bill|expense
    vendor_id: Optional[str] = None
    category_id: Optional[str] = None
    due_date: Optional[str] = None
    status: Optional[str] = None       # default: 'open' for bill, 'paid' for expense
    paid_date: Optional[str] = None
    payment_method: Optional[str] = None
    reference: Optional[str] = None
    memo: Optional[str] = None
    bank_transaction_id: Optional[str] = None

class BillUpdate(BaseModel):
    bill_date: Optional[str] = None
    amount: Optional[float] = None
    vendor_id: Optional[str] = None
    category_id: Optional[str] = None
    due_date: Optional[str] = None
    paid_date: Optional[str] = None
    payment_method: Optional[str] = None
    reference: Optional[str] = None
    memo: Optional[str] = None

class BillPay(BaseModel):
    paid_date: str
    payment_method: Optional[str] = None
    reference: Optional[str] = None


def _audit(conn, tenant_id: str, user_id: str, action: str, resource: str, resource_id: str):
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (tenant_id, user_id, action, resource, resource_id, details)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (tenant_id, user_id, action, resource, resource_id, "{}"))
    except Exception:
        pass


BILL_SELECT = """
    SELECT b.id, b.vendor_id, b.category_id, b.bill_type, b.bill_date, b.due_date,
           b.amount, b.status, b.paid_date, b.payment_method, b.reference, b.memo,
           b.bank_transaction_id, b.created_at, v.name, ec.name
    FROM bills b
    LEFT JOIN vendors v ON v.id = b.vendor_id
    LEFT JOIN expense_categories ec ON ec.id = b.category_id
"""


def _bill_dict(r) -> dict:
    return {
        "id": str(r[0]),
        "vendor_id": str(r[1]) if r[1] else None,
        "category_id": str(r[2]) if r[2] else None,
        "bill_type": r[3],
        "bill_date": str(r[4]),
        "due_date": str(r[5]) if r[5] else None,
        "amount": float(r[6]),
        "status": r[7],
        "paid_date": str(r[8]) if r[8] else None,
        "payment_method": r[9],
        "reference": r[10],
        "memo": r[11],
        "bank_transaction_id": str(r[12]) if r[12] else None,
        "created_at": str(r[13]),
        "vendor_name": r[14],
        "category_name": r[15],
    }


# ── Summary (declared before /{bill_id}) ────────────────────────────

@router.get("/summary")
def bills_summary(from_date: Optional[str] = None, to_date: Optional[str] = None,
                  user: dict = Depends(require_expenses_read)):
    """Expense totals grouped by category for a date range."""
    conn = get_db()
    cur = conn.cursor()
    query = """
        SELECT COALESCE(ec.name, 'Uncategorized'), COUNT(*), SUM(b.amount)
        FROM bills b
        LEFT JOIN expense_categories ec ON ec.id = b.category_id
        WHERE b.tenant_id = %s AND b.status != 'voided'
    """
    params = [user["tenant_id"]]
    if from_date:
        query += " AND b.bill_date >= %s"
        params.append(from_date)
    if to_date:
        query += " AND b.bill_date <= %s"
        params.append(to_date)
    query += " GROUP BY ec.name ORDER BY SUM(b.amount) DESC"
    cur.execute(query, tuple(params))
    by_category = [{"category": r[0], "count": r[1], "total": float(r[2])} for r in cur.fetchall()]

    cur.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN status = 'open' THEN amount END), 0),
            COALESCE(SUM(CASE WHEN status = 'open' AND due_date < CURRENT_DATE THEN amount END), 0)
        FROM bills WHERE tenant_id = %s
    """, (user["tenant_id"],))
    open_total, overdue_total = cur.fetchone()
    conn.close()
    return {
        "by_category": by_category,
        "total": sum(c["total"] for c in by_category),
        "open_total": float(open_total),
        "overdue_total": float(overdue_total),
    }


# ── CRUD ────────────────────────────────────────────────────────────

@router.get("")
def list_bills(status: Optional[str] = None, vendor_id: Optional[str] = None,
               category_id: Optional[str] = None, bill_type: Optional[str] = None,
               from_date: Optional[str] = None, to_date: Optional[str] = None,
               q: Optional[str] = None, limit: int = 200, offset: int = 0,
               user: dict = Depends(require_expenses_read)):
    conn = get_db()
    cur = conn.cursor()
    query = BILL_SELECT + " WHERE b.tenant_id = %s"
    params = [user["tenant_id"]]
    if status:
        query += " AND b.status = %s"
        params.append(status)
    if vendor_id:
        query += " AND b.vendor_id = %s"
        params.append(vendor_id)
    if category_id:
        query += " AND b.category_id = %s"
        params.append(category_id)
    if bill_type:
        query += " AND b.bill_type = %s"
        params.append(bill_type)
    if from_date:
        query += " AND b.bill_date >= %s"
        params.append(from_date)
    if to_date:
        query += " AND b.bill_date <= %s"
        params.append(to_date)
    if q:
        query += " AND (v.name ILIKE %s OR b.memo ILIKE %s OR b.reference ILIKE %s)"
        params.extend([f"%{q}%"] * 3)
    query += " ORDER BY b.bill_date DESC, b.created_at DESC LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = [_bill_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.post("")
def create_bill(data: BillCreate, user: dict = Depends(require_expenses_write)):
    if data.bill_type not in ("bill", "expense"):
        raise HTTPException(status_code=400, detail="bill_type must be 'bill' or 'expense'")
    status = data.status or ("open" if data.bill_type == "bill" else "paid")
    if status not in ("open", "paid"):
        raise HTTPException(status_code=400, detail="status must be 'open' or 'paid'")
    paid_date = data.paid_date
    if status == "paid" and not paid_date:
        paid_date = data.bill_date

    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO bills (tenant_id, vendor_id, category_id, bill_type, bill_date,
                           due_date, amount, status, paid_date, payment_method,
                           reference, memo, bank_transaction_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
    """, (user["tenant_id"], data.vendor_id, data.category_id, data.bill_type,
          data.bill_date, data.due_date, data.amount, status, paid_date,
          data.payment_method, data.reference, data.memo, data.bank_transaction_id))
    bill_id = str(cur.fetchone()[0])
    _audit(conn, user["tenant_id"], user["sub"], "create_bill", "bills", bill_id)
    conn.commit()
    cur.execute(BILL_SELECT + " WHERE b.id = %s", (bill_id,))
    result = _bill_dict(cur.fetchone())
    conn.close()
    return result


@router.get("/{bill_id}")
def get_bill(bill_id: str, user: dict = Depends(require_expenses_read)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(BILL_SELECT + " WHERE b.id = %s AND b.tenant_id = %s",
                (bill_id, user["tenant_id"]))
    row = cur.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Bill not found")
    return _bill_dict(row)


@router.patch("/{bill_id}")
def update_bill(bill_id: str, data: BillUpdate, user: dict = Depends(require_expenses_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM bills WHERE id = %s AND tenant_id = %s",
                (bill_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Bill not found")

    fields, params = [], []
    for col in ("bill_date", "amount", "vendor_id", "category_id", "due_date",
                "paid_date", "payment_method", "reference", "memo"):
        val = getattr(data, col)
        if val is not None:
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(bill_id)
        cur.execute(f"UPDATE bills SET {', '.join(fields)} WHERE id = %s", tuple(params))
        _audit(conn, user["tenant_id"], user["sub"], "update_bill", "bills", bill_id)
        conn.commit()

    cur.execute(BILL_SELECT + " WHERE b.id = %s", (bill_id,))
    result = _bill_dict(cur.fetchone())
    conn.close()
    return result


@router.patch("/{bill_id}/pay")
def pay_bill(bill_id: str, data: BillPay, user: dict = Depends(require_expenses_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT status FROM bills WHERE id = %s AND tenant_id = %s",
                (bill_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Bill not found")
    if row[0] == "voided":
        conn.close()
        raise HTTPException(status_code=400, detail="Cannot pay a voided bill")
    cur.execute("""
        UPDATE bills SET status = 'paid', paid_date = %s, payment_method = %s, reference = %s
        WHERE id = %s
    """, (data.paid_date, data.payment_method, data.reference, bill_id))
    _audit(conn, user["tenant_id"], user["sub"], "pay_bill", "bills", bill_id)
    conn.commit()
    cur.execute(BILL_SELECT + " WHERE b.id = %s", (bill_id,))
    result = _bill_dict(cur.fetchone())
    conn.close()
    return result


@router.patch("/{bill_id}/void")
def void_bill(bill_id: str, user: dict = Depends(require_expenses_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM bills WHERE id = %s AND tenant_id = %s",
                (bill_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Bill not found")
    cur.execute("UPDATE bills SET status = 'voided' WHERE id = %s", (bill_id,))
    _audit(conn, user["tenant_id"], user["sub"], "void_bill", "bills", bill_id)
    conn.commit()
    cur.execute(BILL_SELECT + " WHERE b.id = %s", (bill_id,))
    result = _bill_dict(cur.fetchone())
    conn.close()
    return result


@router.delete("/{bill_id}")
def delete_bill(bill_id: str, user: dict = Depends(require_expenses_delete)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM bills WHERE id = %s AND tenant_id = %s",
                (bill_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Bill not found")
    cur.execute("DELETE FROM bills WHERE id = %s", (bill_id,))
    _audit(conn, user["tenant_id"], user["sub"], "delete_bill", "bills", bill_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": bill_id}
