"""Vendor + expense category CRUD."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from shared.auth import decode_token, get_db, require_permission

router = APIRouter(tags=["vendors"])


# ── Auth dependencies ───────────────────────────────────────────────

def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_vendors_read(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "vendors", "read"):
        raise HTTPException(status_code=403, detail="Vendors: read access denied")
    return user


def require_vendors_write(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "vendors", "write"):
        raise HTTPException(status_code=403, detail="Vendors: write access denied")
    return user


def require_vendors_delete(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "vendors", "delete"):
        raise HTTPException(status_code=403, detail="Vendors: delete access denied")
    return user


# ── Models ──────────────────────────────────────────────────────────

class VendorCreate(BaseModel):
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    notes: Optional[str] = None
    is_active: bool = True

class VendorUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    notes: Optional[str] = None
    is_active: Optional[bool] = None

class CategoryCreate(BaseModel):
    name: str
    sort_order: int = 0

class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    is_active: Optional[bool] = None
    sort_order: Optional[int] = None


def _audit(conn, tenant_id: str, user_id: str, action: str, resource: str, resource_id: str):
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO audit_log (tenant_id, user_id, action, resource, resource_id, details)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (tenant_id, user_id, action, resource, resource_id, "{}"))
    except Exception:
        pass


def _vendor_dict(r) -> dict:
    return {
        "id": str(r[0]), "name": r[1], "email": r[2], "phone": r[3],
        "address": r[4], "notes": r[5], "is_active": r[6], "created_at": str(r[7]),
    }


# ── Vendors ─────────────────────────────────────────────────────────

@router.get("/vendors")
def list_vendors(q: Optional[str] = None, is_active: Optional[bool] = None,
                 limit: int = 200, offset: int = 0,
                 user: dict = Depends(require_vendors_read)):
    conn = get_db()
    cur = conn.cursor()
    query = """
        SELECT id, name, email, phone, address, notes, is_active, created_at
        FROM vendors WHERE tenant_id = %s
    """
    params = [user["tenant_id"]]
    if q:
        query += " AND name ILIKE %s"
        params.append(f"%{q}%")
    if is_active is not None:
        query += " AND is_active = %s"
        params.append(is_active)
    query += " ORDER BY name LIMIT %s OFFSET %s"
    params.extend([limit, offset])
    cur.execute(query, tuple(params))
    result = [_vendor_dict(r) for r in cur.fetchall()]
    conn.close()
    return result


@router.post("/vendors")
def create_vendor(data: VendorCreate, user: dict = Depends(require_vendors_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM vendors WHERE tenant_id = %s AND name = %s",
                (user["tenant_id"], data.name))
    if cur.fetchone():
        conn.close()
        raise HTTPException(status_code=409, detail="A vendor with that name already exists")
    cur.execute("""
        INSERT INTO vendors (tenant_id, name, email, phone, address, notes, is_active)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        RETURNING id, name, email, phone, address, notes, is_active, created_at
    """, (user["tenant_id"], data.name, data.email, data.phone, data.address,
          data.notes, data.is_active))
    row = cur.fetchone()
    _audit(conn, user["tenant_id"], user["sub"], "create_vendor", "vendors", str(row[0]))
    conn.commit()
    result = _vendor_dict(row)
    conn.close()
    return result


@router.patch("/vendors/{vendor_id}")
def update_vendor(vendor_id: str, data: VendorUpdate, user: dict = Depends(require_vendors_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM vendors WHERE id = %s AND tenant_id = %s",
                (vendor_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Vendor not found")

    fields, params = [], []
    for col in ("name", "email", "phone", "address", "notes", "is_active"):
        val = getattr(data, col)
        if val is not None:
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(vendor_id)
        cur.execute(f"UPDATE vendors SET {', '.join(fields)} WHERE id = %s", tuple(params))
        _audit(conn, user["tenant_id"], user["sub"], "update_vendor", "vendors", vendor_id)
        conn.commit()

    cur.execute("""
        SELECT id, name, email, phone, address, notes, is_active, created_at
        FROM vendors WHERE id = %s
    """, (vendor_id,))
    result = _vendor_dict(cur.fetchone())
    conn.close()
    return result


@router.delete("/vendors/{vendor_id}")
def delete_vendor(vendor_id: str, user: dict = Depends(require_vendors_delete)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM vendors WHERE id = %s AND tenant_id = %s",
                (vendor_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Vendor not found")
    cur.execute("SELECT COUNT(*) FROM bills WHERE vendor_id = %s", (vendor_id,))
    n = cur.fetchone()[0]
    if n:
        conn.close()
        raise HTTPException(status_code=400,
                            detail=f"Vendor has {n} bill(s); deactivate it instead of deleting")
    cur.execute("DELETE FROM vendors WHERE id = %s", (vendor_id,))
    _audit(conn, user["tenant_id"], user["sub"], "delete_vendor", "vendors", vendor_id)
    conn.commit()
    conn.close()
    return {"deleted": True, "id": vendor_id}


# ── Expense categories ──────────────────────────────────────────────

@router.get("/expense-categories")
def list_categories(include_inactive: bool = False,
                    user: dict = Depends(require_vendors_read)):
    conn = get_db()
    cur = conn.cursor()
    query = """
        SELECT id, name, is_active, sort_order
        FROM expense_categories WHERE tenant_id = %s
    """
    params = [user["tenant_id"]]
    if not include_inactive:
        query += " AND is_active = TRUE"
    query += " ORDER BY sort_order, name"
    cur.execute(query, tuple(params))
    result = [{"id": str(r[0]), "name": r[1], "is_active": r[2], "sort_order": r[3]}
              for r in cur.fetchall()]
    conn.close()
    return result


@router.post("/expense-categories")
def create_category(data: CategoryCreate, user: dict = Depends(require_vendors_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO expense_categories (tenant_id, name, sort_order)
        VALUES (%s,%s,%s)
        ON CONFLICT (tenant_id, name) DO NOTHING
        RETURNING id, name, is_active, sort_order
    """, (user["tenant_id"], data.name, data.sort_order))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=409, detail="Category already exists")
    _audit(conn, user["tenant_id"], user["sub"], "create_category", "expense_categories", str(row[0]))
    conn.commit()
    result = {"id": str(row[0]), "name": row[1], "is_active": row[2], "sort_order": row[3]}
    conn.close()
    return result


@router.patch("/expense-categories/{category_id}")
def update_category(category_id: str, data: CategoryUpdate, user: dict = Depends(require_vendors_write)):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM expense_categories WHERE id = %s AND tenant_id = %s",
                (category_id, user["tenant_id"]))
    if not cur.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Category not found")

    fields, params = [], []
    for col in ("name", "is_active", "sort_order"):
        val = getattr(data, col)
        if val is not None:
            fields.append(f"{col} = %s"); params.append(val)
    if fields:
        params.append(category_id)
        cur.execute(f"UPDATE expense_categories SET {', '.join(fields)} WHERE id = %s", tuple(params))
        conn.commit()

    cur.execute("SELECT id, name, is_active, sort_order FROM expense_categories WHERE id = %s",
                (category_id,))
    r = cur.fetchone()
    conn.close()
    return {"id": str(r[0]), "name": r[1], "is_active": r[2], "sort_order": r[3]}
