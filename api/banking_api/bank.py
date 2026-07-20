"""Bank transaction review endpoints + manual CSV upload."""
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel

from shared.auth import decode_token, get_db, require_permission
from invoices_api.payments import _refresh_invoice_status
from .chase_parser import account_label_from_filename, parse_chase_csv
from .scanner import import_rows

router = APIRouter(prefix="/bank", tags=["banking"])


# ── Auth dependencies ───────────────────────────────────────────────

def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_banking_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "banking", "read"):
        raise HTTPException(status_code=403, detail="Banking: read access denied")
    return user


def require_banking_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "banking", "write"):
        raise HTTPException(status_code=403, detail="Banking: write access denied")
    return user


# ── Models ──────────────────────────────────────────────────────────

class ApplicationIn(BaseModel):
    invoice_id: str
    amount: float

class CategorizeIn(BaseModel):
    match_type: Optional[str] = None   # expense|invoice_payment|driver_pay|transfer|owner_draw|other
    ignored: bool = False
    notes: Optional[str] = None
    # expense path
    category_id: Optional[str] = None
    vendor_id: Optional[str] = None
    bill_id: Optional[str] = None      # link to an existing open bill instead of creating one
    # invoice_payment path
    applications: list[ApplicationIn] = []
    method: Optional[str] = None
    client_account_id: Optional[str] = None
    # driver_pay path
    settlement_id: Optional[str] = None


def _audit(conn, tenant_id: str, user_id: str, action: str, resource: str, resource_id: str):
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (tenant_id, user_id, action, resource, resource_id, details)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (tenant_id, user_id, action, resource, resource_id, "{}"))
    except Exception:
        pass


TXN_SELECT = """
    SELECT t.id, t.account_label, t.details, t.posting_date, t.description,
           t.amount, t.txn_type, t.balance, t.check_number, t.review_status,
           t.match_type, t.matched_bill_id, t.matched_payment_id,
           t.matched_settlement_id, t.category_id, t.notes, t.created_at,
           ec.name
    FROM bank_transactions t
    LEFT JOIN expense_categories ec ON ec.id = t.category_id
"""


def _txn_dict(r) -> dict:
    return {
        "id": str(r[0]), "account_label": r[1], "details": r[2],
        "posting_date": str(r[3]), "description": r[4], "amount": float(r[5]),
        "txn_type": r[6], "balance": float(r[7]) if r[7] is not None else None,
        "check_number": r[8], "review_status": r[9], "match_type": r[10],
        "matched_bill_id": str(r[11]) if r[11] else None,
        "matched_payment_id": str(r[12]) if r[12] else None,
        "matched_settlement_id": str(r[13]) if r[13] else None,
        "category_id": str(r[14]) if r[14] else None,
        "notes": r[15], "created_at": str(r[16]), "category_name": r[17],
    }


# ── Import (upload fallback) ────────────────────────────────────────

@router.post("/import")
async def upload_csv(file: UploadFile = File(...), user: dict = Depends(require_banking_write)):
    label = account_label_from_filename(file.filename or "")
    if label is None:
        raise HTTPException(
            status_code=400,
            detail="Filename must look like Chase9831_Activity_20260719.CSV "
                   "(keep Chase's original name)")
    content = await file.read()
    try:
        rows = parse_chase_csv(content, label)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    conn = get_db()
    try:
        result = import_rows(conn, user["tenant_id"], file.filename, rows,
                             source="upload", imported_by=user["sub"])
        _audit(conn, user["tenant_id"], user["sub"], "bank_import", "bank_import_batches",
               result["batch_id"])
        conn.commit()
    finally:
        conn.close()
    return result


@router.get("/imports")
def list_imports(limit: int = 50, user: dict = Depends(require_banking_read)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT id, filename, source, row_count, inserted_count, duplicate_count, created_at
        FROM bank_import_batches WHERE tenant_id = %s
        ORDER BY created_at DESC LIMIT %s
    """, (user["tenant_id"], limit))
    result = [
        {"id": str(r[0]), "filename": r[1], "source": r[2], "row_count": r[3],
         "inserted_count": r[4], "duplicate_count": r[5], "created_at": str(r[6])}
        for r in cur.fetchall()
    ]
    conn.close()
    return result


# ── Transactions ────────────────────────────────────────────────────

@router.get("/transactions")
def list_transactions(review_status: Optional[str] = None,
                      match_type: Optional[str] = None,
                      account_label: Optional[str] = None,
                      from_date: Optional[str] = None,
                      to_date: Optional[str] = None,
                      q: Optional[str] = None,
                      limit: int = 200, offset: int = 0,
                      user: dict = Depends(require_banking_read)):
    conn = get_db()
    cur = conn.cursor()
    query = TXN_SELECT + " WHERE t.tenant_id = %s"
    params = [user["tenant_id"]]
    if review_status:
        query += " AND t.review_status = %s"
        params.append(review_status)
    if match_type:
        query += " AND t.match_type = %s"
        params.append(match_type)
    if account_label:
        query += " AND t.account_label = %s"
        params.append(account_label)
    if from_date:
        query += " AND t.posting_date >= %s"
        params.append(from_date)
    if to_date:
        query += " AND t.posting_date <= %s"
        params.append(to_date)
    if q:
        query += " AND (t.description ILIKE %s OR t.check_number ILIKE %s)"
        params.extend([f"%{q}%"] * 2)
    query += """ ORDER BY (t.review_status = 'unreviewed') DESC,
                 t.posting_date DESC, t.created_at DESC LIMIT %s OFFSET %s"""
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = [_txn_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.get("/transactions/{txn_id}/suggestions")
def txn_suggestions(txn_id: str, user: dict = Depends(require_banking_read)):
    """Open invoices / bills that plausibly match this transaction."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT amount, description FROM bank_transactions WHERE id = %s AND tenant_id = %s",
                (txn_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Transaction not found")
    amount, description = float(row[0]), row[1]

    invoices, bills = [], []
    if amount > 0:  # money in → candidate invoice payments
        cur.execute("""
            SELECT i.id, i.invoice_number, i.due_date, b.balance_due, c.name,
                   (ABS(b.balance_due - %s) < 0.005) AS exact
            FROM invoices i
            JOIN invoice_balances b ON b.invoice_id = i.id
            LEFT JOIN client_accounts ca ON ca.id = i.client_account_id
            LEFT JOIN clients c ON c.id = ca.client_id
            WHERE i.tenant_id = %s AND i.status IN ('sent','partial','overdue')
              AND b.balance_due > 0
              AND (ABS(b.balance_due - %s) < 0.005
                   OR (c.name IS NOT NULL AND %s ILIKE '%%' || split_part(c.name, ' ', 1) || '%%'))
            ORDER BY exact DESC, i.due_date NULLS LAST
            LIMIT 10
        """, (amount, user["tenant_id"], amount, description))
        invoices = [
            {"id": str(r[0]), "invoice_number": r[1],
             "due_date": str(r[2]) if r[2] else None,
             "balance_due": float(r[3]), "client_name": r[4], "exact_match": r[5]}
            for r in cur.fetchall()
        ]
    else:  # money out → candidate open bills
        cur.execute("""
            SELECT b.id, b.bill_date, b.due_date, b.amount, v.name, ec.name
            FROM bills b
            LEFT JOIN vendors v ON v.id = b.vendor_id
            LEFT JOIN expense_categories ec ON ec.id = b.category_id
            WHERE b.tenant_id = %s AND b.status = 'open'
              AND ABS(b.amount - %s) < 0.005
            ORDER BY b.due_date NULLS LAST
            LIMIT 10
        """, (user["tenant_id"], abs(amount)))
        bills = [
            {"id": str(r[0]), "bill_date": str(r[1]),
             "due_date": str(r[2]) if r[2] else None, "amount": float(r[3]),
             "vendor_name": r[4], "category_name": r[5]}
            for r in cur.fetchall()
        ]
    conn.close()
    return {"invoices": invoices, "bills": bills}


@router.patch("/transactions/{txn_id}/categorize")
def categorize_txn(txn_id: str, data: CategorizeIn, user: dict = Depends(require_banking_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT amount, posting_date, description, review_status
        FROM bank_transactions WHERE id = %s AND tenant_id = %s
    """, (txn_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Transaction not found")
    amount, posting_date, description, review_status = float(row[0]), row[1], row[2], row[3]
    if review_status == "categorized":
        conn.close()
        raise HTTPException(status_code=400,
                            detail="Already categorized — un-ignore/reset it first if needed")

    # Ignore path
    if data.ignored:
        cur.execute("""
            UPDATE bank_transactions SET review_status = 'ignored', notes = COALESCE(%s, notes)
            WHERE id = %s
        """, (data.notes, txn_id))
        conn.commit()
        conn.close()
        return {"id": txn_id, "review_status": "ignored"}

    if data.match_type not in ("expense", "invoice_payment", "driver_pay",
                               "transfer", "owner_draw", "other"):
        conn.close()
        raise HTTPException(status_code=400, detail="Invalid match_type")

    matched_bill_id = None
    matched_payment_id = None
    matched_settlement_id = None

    if data.match_type == "expense":
        if amount >= 0:
            conn.close()
            raise HTTPException(status_code=400, detail="Expense must be a debit (negative amount)")
        if data.bill_id:
            # Link + pay an existing open bill
            cur.execute("""
                SELECT status FROM bills WHERE id = %s AND tenant_id = %s
            """, (data.bill_id, user["tenant_id"]))
            b = cur.fetchone()
            if not b:
                conn.close()
                raise HTTPException(status_code=404, detail="Bill not found")
            if b[0] != "open":
                conn.close()
                raise HTTPException(status_code=400, detail=f"Bill is {b[0]}, expected open")
            cur.execute("""
                UPDATE bills SET status = 'paid', paid_date = %s,
                       payment_method = COALESCE(payment_method, 'bank'),
                       bank_transaction_id = %s
                WHERE id = %s
            """, (posting_date, txn_id, data.bill_id))
            matched_bill_id = data.bill_id
        else:
            # Create a paid expense from the transaction
            cur.execute("""
                INSERT INTO bills (tenant_id, vendor_id, category_id, bill_type, bill_date,
                                   amount, status, paid_date, payment_method, memo,
                                   bank_transaction_id)
                VALUES (%s,%s,%s,'expense',%s,%s,'paid',%s,'bank',%s,%s)
                RETURNING id
            """, (user["tenant_id"], data.vendor_id, data.category_id, posting_date,
                  abs(amount), posting_date, data.notes or description, txn_id))
            matched_bill_id = str(cur.fetchone()[0])

    elif data.match_type == "invoice_payment":
        if amount <= 0:
            conn.close()
            raise HTTPException(status_code=400, detail="Invoice payment must be a credit (positive amount)")
        if not data.applications:
            conn.close()
            raise HTTPException(status_code=400, detail="Provide applications: [{invoice_id, amount}]")
        applied_total = sum(a.amount for a in data.applications)
        if applied_total - amount > 0.005:
            conn.close()
            raise HTTPException(status_code=400,
                                detail=f"Applied ${applied_total:.2f} exceeds transaction amount ${amount:.2f}")
        for app in data.applications:
            cur.execute("""
                SELECT i.status, b.balance_due FROM invoices i
                JOIN invoice_balances b ON b.invoice_id = i.id
                WHERE i.id = %s AND i.tenant_id = %s
            """, (app.invoice_id, user["tenant_id"]))
            r = cur.fetchone()
            if not r:
                conn.close()
                raise HTTPException(status_code=404, detail=f"Invoice {app.invoice_id} not found")
            if r[0] in ("draft", "voided"):
                conn.close()
                raise HTTPException(status_code=400, detail=f"Cannot apply payment to a {r[0]} invoice")
            if app.amount - float(r[1]) > 0.005:
                conn.close()
                raise HTTPException(status_code=400,
                                    detail=f"Applying ${app.amount:.2f} exceeds invoice balance ${float(r[1]):.2f}")
        cur.execute("""
            INSERT INTO payments (tenant_id, client_account_id, payment_date, amount,
                                  method, reference, memo, bank_transaction_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
        """, (user["tenant_id"], data.client_account_id, posting_date, amount,
              data.method or "ach", None, description, txn_id))
        matched_payment_id = str(cur.fetchone()[0])
        for app in data.applications:
            cur.execute("""
                INSERT INTO payment_applications (payment_id, invoice_id, amount_applied)
                VALUES (%s,%s,%s)
            """, (matched_payment_id, app.invoice_id, app.amount))
            cur.execute("""
                INSERT INTO invoice_events (invoice_id, event_type, notes)
                VALUES (%s, 'payment', %s)
            """, (app.invoice_id,
                  f"${app.amount:.2f} bank deposit matched by {user['email']}"))
        for app in data.applications:
            _refresh_invoice_status(conn, app.invoice_id, user["email"])

    elif data.match_type == "driver_pay":
        if data.settlement_id:
            cur.execute("SELECT id FROM settlements WHERE id = %s AND tenant_id = %s",
                        (data.settlement_id, user["tenant_id"]))
            if not cur.fetchone():
                conn.close()
                raise HTTPException(status_code=404, detail="Settlement not found")
            cur.execute("""
                UPDATE settlements SET status = 'paid', paid_date = %s
                WHERE id = %s AND status != 'paid'
            """, (posting_date, data.settlement_id))
            matched_settlement_id = data.settlement_id
    # transfer / owner_draw / other need no side effects

    cur.execute("""
        UPDATE bank_transactions
        SET review_status = 'categorized', match_type = %s,
            matched_bill_id = %s, matched_payment_id = %s, matched_settlement_id = %s,
            category_id = %s, notes = COALESCE(%s, notes)
        WHERE id = %s
    """, (data.match_type, matched_bill_id, matched_payment_id, matched_settlement_id,
          data.category_id, data.notes, txn_id))

    _audit(conn, user["tenant_id"], user["sub"], f"bank_categorize_{data.match_type}",
           "bank_transactions", txn_id)
    conn.commit()

    cur.execute(TXN_SELECT + " WHERE t.id = %s", (txn_id,))
    result = _txn_dict(cur.fetchone())
    conn.close()
    return result


@router.patch("/transactions/{txn_id}/reset")
def reset_txn(txn_id: str, user: dict = Depends(require_banking_write)):
    """Undo categorization (does NOT delete created bills/payments — remove those first)."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT matched_bill_id, matched_payment_id FROM bank_transactions
        WHERE id = %s AND tenant_id = %s
    """, (txn_id, user["tenant_id"]))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Transaction not found")
    if row[0] or row[1]:
        conn.close()
        raise HTTPException(status_code=400,
                            detail="Delete the linked bill/payment first, then reset")
    cur.execute("""
        UPDATE bank_transactions
        SET review_status = 'unreviewed', match_type = NULL,
            matched_settlement_id = NULL, category_id = NULL
        WHERE id = %s
    """, (txn_id,))
    conn.commit()
    conn.close()
    return {"id": txn_id, "review_status": "unreviewed"}
