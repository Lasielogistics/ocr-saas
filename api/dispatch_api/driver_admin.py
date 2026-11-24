"""Driver account provisioning — invites a driver to Supabase so they can use the app.

The Android app authenticates against Supabase and has no sign-up screen, and
dispatch_api/driver_auth.py maps the token's email claim onto drivers.email. So a driver
can only log in once a Supabase user exists on that exact address. This endpoint creates
it by sending Supabase's invite email, which lets the driver set their own password.

Requires SUPABASE_SERVICE_ROLE_KEY. That key bypasses RLS and must stay server-side —
never ship it to the browser or the app. Without it this endpoint returns 503 with an
explanation rather than failing obscurely.

Requires migration 004_driver_profile.sql (supabase_invited_at).

Deployed to /data/projects/tms/api/dispatch_api/driver_admin.py and registered in
api/main.py. Copy kept here for version control.
"""
from __future__ import annotations

import os

import httpx
from fastapi import APIRouter, Depends, HTTPException

from dispatch_api.helpers import audit
from settlements_api.drivers import require_drivers_write
from shared.auth import get_db

router = APIRouter(tags=["driver-admin"])

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
# Where Supabase sends the driver after they accept. The app handles login itself, so
# this only needs to be a page that tells them they're set up.
INVITE_REDIRECT = os.getenv("DRIVER_INVITE_REDIRECT", "")


@router.get("/drivers/invite-status")
def invite_status(user: dict = Depends(require_drivers_write)):
    """Whether driver invites are configured, so the UI can explain itself."""
    return {
        "configured": bool(SERVICE_ROLE_KEY and SUPABASE_URL),
        "supabase_url_set": bool(SUPABASE_URL),
        "service_role_key_set": bool(SERVICE_ROLE_KEY),
        "detail": (
            "Ready." if (SERVICE_ROLE_KEY and SUPABASE_URL)
            else "Set SUPABASE_SERVICE_ROLE_KEY (and SUPABASE_URL) on tms-api, then restart it."
        ),
    }


@router.post("/drivers/{driver_id}/invite")
def invite_driver(driver_id: str, user: dict = Depends(require_drivers_write)):
    """Email this driver a Supabase invite so they can set a password and sign in."""
    if not SUPABASE_URL or not SERVICE_ROLE_KEY:
        raise HTTPException(
            status_code=503,
            detail="Driver invites are not configured: SUPABASE_SERVICE_ROLE_KEY is missing "
                   "on tms-api. Add it to the container environment and restart.",
        )

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT name, email FROM drivers WHERE id = %s AND tenant_id = %s",
                    (driver_id, user["tenant_id"]))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Driver not found")
        name, email = row[0], (row[1] or "").strip().lower()
        if not email:
            raise HTTPException(
                status_code=422,
                detail="This driver has no email address. Add one first — the app matches "
                       "the Supabase login to drivers.email.",
            )

        payload: dict = {"email": email, "data": {"full_name": name, "role": "driver"}}
        if INVITE_REDIRECT:
            payload["redirect_to"] = INVITE_REDIRECT

        try:
            resp = httpx.post(
                f"{SUPABASE_URL}/auth/v1/invite",
                json=payload,
                headers={
                    "apikey": SERVICE_ROLE_KEY,
                    "Authorization": f"Bearer {SERVICE_ROLE_KEY}",
                    "Content-Type": "application/json",
                },
                timeout=20,
            )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Could not reach Supabase: {exc}")

        if resp.status_code >= 400:
            detail = resp.text[:300]
            # Already-registered is a normal outcome, not a failure worth a red banner.
            if resp.status_code in (409, 422) and "already" in detail.lower():
                cur.execute("UPDATE drivers SET supabase_invited_at = now() WHERE id = %s",
                            (driver_id,))
                audit(conn, user["tenant_id"], user["sub"], "driver_invite_existing",
                      "drivers", driver_id, {"email": email})
                conn.commit()
                return {"invited": False, "already_registered": True, "email": email,
                        "detail": "That address already has a Supabase account — the driver "
                                  "can sign in with it now."}
            raise HTTPException(status_code=502,
                                detail=f"Supabase rejected the invite ({resp.status_code}): {detail}")

        cur.execute("UPDATE drivers SET supabase_invited_at = now() WHERE id = %s", (driver_id,))
        audit(conn, user["tenant_id"], user["sub"], "driver_invite", "drivers", driver_id,
              {"email": email})
        conn.commit()
    finally:
        conn.close()

    return {"invited": True, "already_registered": False, "email": email,
            "detail": f"Invite sent to {email}. They set their own password from the email."}
