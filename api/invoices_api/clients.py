"""Client / client account / rate sheet CRUD + container picker search."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from shared.auth import decode_token, get_db, require_permission

router = APIRouter(tags=["clients"])


# ── Auth dependencies ───────────────────────────────────────────────

def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_clients_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "clients", "read"):
        raise HTTPException(status_code=403, detail="Clients: read access denied")
    return user


def require_clients_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "clients", "write"):
        raise HTTPException(status_code=403, detail="Clients: write access denied")
    return user


def require_clients_delete(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "clients", "delete"):
        raise HTTPException(status_code=403, detail="Clients: delete access denied")
    return user


def require_rates_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "rate_sheets", "read"):
        raise HTTPException(status_code=403, detail="Rate sheets: read access denied")
    return user


def require_rates_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "rate_sheets", "write"):
        raise HTTPException(status_code=403, detail="Rate sheets: write access denied")
    return user


def require_containers_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "containers", "read"):
        raise HTTPException(status_code=403, detail="Containers: read access denied")
    return user


# ── Models ──────────────────────────────────────────────────────────

class ClientCreate(BaseModel):
    name: str
    client_type: str = "direct"  # direct|broker
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None

class ClientUpdate(BaseModel):
    name: Optional[str] = None
    client_type: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None

class AccountCreate(BaseModel):
    client_id: str
    account_name: str
    account_code: str
    billing_contact_email: Optional[str] = None
    payment_terms_days: int = 30
    is_active: bool = True

class AccountUpdate(BaseModel):
    account_name: Optional[str] = None
    account_code: Optional[str] = None
    billing_contact_email: Optional[str] = None
    payment_terms_days: Optional[int] = None
    is_active: Optional[bool] = None

class RateSheetCreate(BaseModel):
    client_account_id: str
    description: str
    rate_type: str = "per_container"  # per_container|flat|per_chassis
    amount: float
    product_service: str
    effective_from: str  # YYYY-MM-DD
    effective_to: Optional[str] = None

class RateSheetUpdate(BaseModel):
    description: Optional[str] = None
    rate_type: Optional[str] = None
    amount: Optional[float] = None
    product_service: Optional[str] = None
    effective_from: Optional[str] = None
    effective_to: Optional[str] = None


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


def _client_dict(r) -> dict:
    return {
        "id": str(r[0]), "name": r[1], "client_type": r[2], "email": r[3],
        "phone": r[4], "address": r[5], "created_at": str(r[6]),
    }


def _account_dict(r) -> dict:
    return {
        "id": str(r[0]), "client_id": str(r[1]), "account_name": r[2],
        "account_code": r[3], "billing_contact_email": r[4],
        "payment_terms_days": r[5], "is_active": r[6],
        "client_name": r[7] if len(r) > 7 else None,
    }


def _rate_dict(r) -> dict:
    return {
        "id": str(r[0]), "client_account_id": str(r[1]), "description": r[2],
        "rate_type": r[3], "amount": float(r[4]), "product_service": r[5],
        "effective_from": str(r[6]) if r[6] else None,
        "effective_to": str(r[7]) if r[7] else None,
    }


# ── Clients ─────────────────────────────────────────────────────────

@router.get("/clients")
def list_clients(q: Optional[str] = None, limit: int = 100, offset: int = 0,
                 user: dict = Depends(require_clients_read)):
    conn = get_db()
    cur = conn.cursor()
    query = """
        SELECT id, name, client_type, email, phone, address, created_at
        FROM clients WHERE tenant_id = %s
    """
    params = [user["tenant_id"]]
    if q:
        query += " AND name ILIKE %s"
        params.append(f"%{q}%")
    query += " ORDER BY name LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = [_client_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.post("/clients")
def create_client(data: ClientCreate, user: dict = Depends(require_clients_write)):
    if data.client_type not in ("direct", "broker"):
        raise HTTPException(status_code=400, detail="client_type must be direct or broker")
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM clients WHERE name = %s", (data.name,))
    if cur.fetchone():
        conn.close()
        raise HTTPException(status_code=409, detail="A client with that name already exists")
    cur.execute("""
        INSERT INTO clients (tenant_id, name, client_type, email, phone, address)
        VALUES (%s,%s,%s,%s,%s,%s)
        RETURNING id, name, client_type, email, phone, address, created_at
    """, (user["tenant_id"], data.name, data.client_type, data.email, data.phone, data.address))
    row = cur.fetchone()
    _audit(conn, user["tenant_id"], user["sub"], "create_client", "clients", str(row[0]))
    conn.commit()
    result = _client_dict(row)
    conn.close()
    return result


@router.patch("/clients/{client_id}")
def update_client(client_id: str, data: ClientUpdate, user: dict = Depends(require_clients_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM clients WHERE id = %s AND tenant_id = %s", (client_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Client not found")

    fields, params = [], []
    for col in ("name", "client_type", "email", "phone", "address"):
        val = getattr(data, col)
        if val is not None:
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(client_id)
        cur.execute(f"UPDATE clients SET {', '.join(fields)} WHERE id = %s", tuple(params))
        _audit(conn, user["tenant_id"], user["sub"], "update_client", "clients", client_id)
        conn.commit()

    cur.execute("""
        SELECT id, name, client_type, email, phone, address, created_at
        FROM clients WHERE id = %s
    """, (client_id,))
    result = _client_dict(cur.fetchone())
    conn.close()
    return result


@router.delete("/clients/{client_id}")
def delete_client(client_id: str, user: dict = Depends(require_clients_delete)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM clients WHERE id = %s AND tenant_id = %s", (client_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Client not found")
    cur.execute("SELECT COUNT(*) FROM client_accounts WHERE client_id = %s", (client_id,))
    n = cur.fetchone()[0]
    if n:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Client has {n} account(s); delete or reassign them first")
    cur.execute("DELETE FROM clients WHERE id = %s", (client_id,))
    _audit(conn, user["tenant_id"], user["sub"], "delete_client", "clients", client_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": client_id}


# ── Client accounts ─────────────────────────────────────────────────

ACCOUNT_SELECT = """
    SELECT ca.id, ca.client_id, ca.account_name, ca.account_code,
           ca.billing_contact_email, ca.payment_terms_days, ca.is_active, c.name
    FROM client_accounts ca
    JOIN clients c ON c.id = ca.client_id
"""


@router.get("/client-accounts")
def list_accounts(client_id: Optional[str] = None, q: Optional[str] = None,
                  is_active: Optional[bool] = None, limit: int = 100, offset: int = 0,
                  user: dict = Depends(require_clients_read)):
    conn = get_db()
    cur = conn.cursor()
    query = ACCOUNT_SELECT + " WHERE ca.tenant_id = %s"
    params = [user["tenant_id"]]
    if client_id:
        query += " AND ca.client_id = %s"
        params.append(client_id)
    if q:
        query += " AND (ca.account_name ILIKE %s OR ca.account_code ILIKE %s OR c.name ILIKE %s)"
        params.extend([f"%{q}%"] * 3)
    if is_active is not None:
        query += " AND ca.is_active = %s"
        params.append(is_active)
    query += " ORDER BY c.name, ca.account_name LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = [_account_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.post("/client-accounts")
def create_account(data: AccountCreate, user: dict = Depends(require_clients_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM clients WHERE id = %s AND tenant_id = %s", (data.client_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Client not found")
    cur.execute("SELECT 1 FROM client_accounts WHERE account_code = %s", (data.account_code,))
    if cur.fetchone():
        conn.close()
        raise HTTPException(status_code=409, detail="Account code already in use")
    cur.execute("""
        INSERT INTO client_accounts
            (tenant_id, client_id, account_name, account_code, billing_contact_email,
             payment_terms_days, is_active)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
    """, (user["tenant_id"], data.client_id, data.account_name, data.account_code,
          data.billing_contact_email, data.payment_terms_days, data.is_active))
    account_id = str(cur.fetchone()[0])
    _audit(conn, user["tenant_id"], user["sub"], "create_account", "client_accounts", account_id)
    conn.commit()
    cur.execute(ACCOUNT_SELECT + " WHERE ca.id = %s", (account_id,))
    result = _account_dict(cur.fetchone())
    conn.close()
    return result


@router.patch("/client-accounts/{account_id}")
def update_account(account_id: str, data: AccountUpdate, user: dict = Depends(require_clients_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM client_accounts WHERE id = %s AND tenant_id = %s",
                (account_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Account not found")

    fields, params = [], []
    for col in ("account_name", "account_code", "billing_contact_email", "payment_terms_days", "is_active"):
        val = getattr(data, col)
        if val is not None:
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(account_id)
        cur.execute(f"UPDATE client_accounts SET {', '.join(fields)} WHERE id = %s", tuple(params))
        _audit(conn, user["tenant_id"], user["sub"], "update_account", "client_accounts", account_id)
        conn.commit()

    cur.execute(ACCOUNT_SELECT + " WHERE ca.id = %s", (account_id,))
    result = _account_dict(cur.fetchone())
    conn.close()
    return result


@router.delete("/client-accounts/{account_id}")
def delete_account(account_id: str, user: dict = Depends(require_clients_delete)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM client_accounts WHERE id = %s AND tenant_id = %s",
                (account_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Account not found")
    cur.execute("SELECT COUNT(*) FROM invoices WHERE client_account_id = %s", (account_id,))
    n = cur.fetchone()[0]
    if n:
        conn.close()
        raise HTTPException(status_code=400,
                            detail=f"Account has {n} invoice(s); deactivate it instead of deleting")
    cur.execute("DELETE FROM client_accounts WHERE id = %s", (account_id,))
    _audit(conn, user["tenant_id"], user["sub"], "delete_account", "client_accounts", account_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": account_id}


# ── Rate sheets ─────────────────────────────────────────────────────

@router.get("/rate-sheets")
def list_rate_sheets(client_account_id: Optional[str] = None, limit: int = 200, offset: int = 0,
                     user: dict = Depends(require_rates_read)):
    conn = get_db()
    cur = conn.cursor()
    query = """
        SELECT id, client_account_id, description, rate_type, amount,
               product_service, effective_from, effective_to
        FROM rate_sheets WHERE tenant_id = %s
    """
    params = [user["tenant_id"]]
    if client_account_id:
        query += " AND client_account_id = %s"
        params.append(client_account_id)
    query += " ORDER BY effective_from DESC LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = [_rate_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.post("/rate-sheets")
def create_rate_sheet(data: RateSheetCreate, user: dict = Depends(require_rates_write)):
    if data.rate_type not in ("per_container", "flat", "per_chassis"):
        raise HTTPException(status_code=400, detail="Invalid rate_type")
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM client_accounts WHERE id = %s AND tenant_id = %s",
                (data.client_account_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Account not found")
    cur.execute("""
        INSERT INTO rate_sheets
            (tenant_id, client_account_id, description, rate_type, amount,
             product_service, effective_from, effective_to)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id, client_account_id, description, rate_type, amount,
                  product_service, effective_from, effective_to
    """, (user["tenant_id"], data.client_account_id, data.description, data.rate_type,
          data.amount, data.product_service, data.effective_from, data.effective_to))
    row = cur.fetchone()
    _audit(conn, user["tenant_id"], user["sub"], "create_rate_sheet", "rate_sheets", str(row[0]))
    conn.commit()
    result = _rate_dict(row)
    conn.close()
    return result


@router.patch("/rate-sheets/{rate_id}")
def update_rate_sheet(rate_id: str, data: RateSheetUpdate, user: dict = Depends(require_rates_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM rate_sheets WHERE id = %s AND tenant_id = %s",
                (rate_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Rate sheet not found")

    fields, params = [], []
    for col in ("description", "rate_type", "amount", "product_service", "effective_from", "effective_to"):
        val = getattr(data, col)
        if val is not None:
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(rate_id)
        cur.execute(f"UPDATE rate_sheets SET {', '.join(fields)} WHERE id = %s", tuple(params))
        _audit(conn, user["tenant_id"], user["sub"], "update_rate_sheet", "rate_sheets", rate_id)
        conn.commit()

    cur.execute("""
        SELECT id, client_account_id, description, rate_type, amount,
               product_service, effective_from, effective_to
        FROM rate_sheets WHERE id = %s
    """, (rate_id,))
    result = _rate_dict(cur.fetchone())
    conn.close()
    return result


@router.delete("/rate-sheets/{rate_id}")
def delete_rate_sheet(rate_id: str, user: dict = Depends(require_rates_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM rate_sheets WHERE id = %s AND tenant_id = %s",
                (rate_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Rate sheet not found")
    cur.execute("DELETE FROM rate_sheets WHERE id = %s", (rate_id,))
    _audit(conn, user["tenant_id"], user["sub"], "delete_rate_sheet", "rate_sheets", rate_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": rate_id}


# ── Container picker search ─────────────────────────────────────────

@router.get("/containers/search")
def search_containers(q: str = "", limit: int = 20,
                      user: dict = Depends(require_containers_read)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT id, container_number
        FROM containers
        WHERE tenant_id = %s AND container_number ILIKE %s
        ORDER BY container_number
        LIMIT %s
    """, (user["tenant_id"], f"%{q}%", limit))
    result = [{"id": str(r[0]), "container_number": r[1]} for r in cur.fetchall()]
    conn.close()
    return result
