"""Supabase-JWT auth for driver-facing dispatch endpoints.

The Android app authenticates with Supabase; the LASIE backend forwards the
driver's Supabase access token here. We verify it with the shared JWT secret
and map the email claim to an active row in the drivers table.
"""
import os

import jwt
from fastapi import HTTPException, Request

from shared.auth import get_db

SUPABASE_JWT_SECRET = os.getenv("SUPABASE_JWT_SECRET", "")


def get_driver(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    if not SUPABASE_JWT_SECRET:
        raise HTTPException(status_code=500, detail="SUPABASE_JWT_SECRET not configured")
    try:
        claims = jwt.decode(
            auth[7:], SUPABASE_JWT_SECRET,
            algorithms=["HS256"], audience="authenticated",
        )
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid token: {exc}")
    email = (claims.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Token has no email")
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, tenant_id, name FROM drivers WHERE lower(email) = %s AND is_active",
        (email,),
    )
    row = cur.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=403, detail="No active driver matches this account")
    return {"driver_id": str(row[0]), "tenant_id": str(row[1]), "name": row[2], "email": email}
