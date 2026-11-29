"""Terminal / portal logins, entered on ui/terminal_logins.html (like Dray Dog's page).

The tms-empties service uses these to sign in to portals whose empty-receiving schedules
sit behind a login (Pier Trucker for PCT / Pier A, Fenix, ETSLink, Ports America, eModal).

Passwords are encrypted with Fernet (key TERMINAL_LOGINS_KEY in docker/.env, passed to
tms-api and tms-empties) and are write-only: no endpoint returns them, and the audit log
records only who saved or removed a login. Admin only.

Requires migration 025_terminal_logins.sql.
"""
from __future__ import annotations

import os
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from dispatch_api.helpers import audit
from shared.auth import get_db
from suggestions_api.suggestions import get_user

router = APIRouter(tags=["terminal-logins"])

# The sites the capture service knows how to sign in to. 'terminals' is what the login
# unlocks on the Empty Receiving chart.
SITES = [
    {"site": "tw_pct", "label": "PCT Forecast (Tideworks)", "url": "https://pct.tideworks.com/fc-PCT/default.do",
     "terminals": ["PCT"], "note": "Its own account, separate from Pier A's."},
    {"site": "tw_piera", "label": "Pier A Forecast (Tideworks)", "url": "https://piera.tideworks.com/fc-PA/default.do",
     "terminals": ["Pier A"], "note": "Its own account, separate from PCT's."},
    {"site": "its", "label": "ITS TMS", "url": "https://tms.itslb.com/tms2/Account/Login",
     "terminals": ["ITS"], "note": "Behind a Cloudflare human check, which TMS can't pass on its own."},
    {"site": "fenix", "label": "Fenix Community Portal", "url": "https://portal.fenixmarineservices.com",
     "terminals": ["FMS"], "note": ""},
    {"site": "etslink", "label": "ETSLink", "url": "https://www.etslink.com",
     "terminals": ["Everport"], "note": ""},
    {"site": "portsamerica", "label": "Ports America TOS portal", "url": "https://tosportal.portsamerica.com",
     "terminals": ["WBCT"], "note": ""},
    {"site": "emodal", "label": "eModal", "url": "https://ecp2.emodal.com",
     "terminals": ["Several"], "note": "Empty Return Instructions lists many terminals and lines in one place."},
    {"site": "yti", "label": "YTI Lynx", "url": "https://lynx.yti.com/Login.aspx",
     "terminals": ["YTI"], "note": "For YTI gate tickets (EIRs)."},
    {"site": "piertrucker", "label": "Pier Trucker", "url": "https://piertrucker.com/account/login",
     "terminals": ["PCT", "Pier A"], "note": "SSA's site; only needed if the Forecast logins above don't work out."},
]
SITE_KEYS = {s["site"] for s in SITES}
OTHER_RE = re.compile(r"^other-[a-z0-9-]{1,40}$")


def _admin(user: dict = Depends(get_user)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only admins can manage terminal logins")
    return user


def _fernet():
    key = os.getenv("TERMINAL_LOGINS_KEY", "").strip()
    if not key:
        raise HTTPException(status_code=503, detail="TERMINAL_LOGINS_KEY is not set on the server")
    from cryptography.fernet import Fernet
    return Fernet(key.encode())


def _check_site(site: str) -> None:
    if site not in SITE_KEYS and not OTHER_RE.match(site):
        raise HTTPException(status_code=404, detail="Unknown site")


class LoginIn(BaseModel):
    username: str
    password: Optional[str] = None      # omitted / empty = keep the saved one
    notes: Optional[str] = None
    label: Optional[str] = None         # 'other' sites only
    login_url: Optional[str] = None     # 'other' sites only


@router.get("/terminal-logins")
def list_logins(user: dict = Depends(_admin)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT l.site, l.label, l.login_url, l.username, l.notes, l.updated_at, u.full_name,
                   l.test_requested_at, l.last_used_at, l.last_ok, l.last_message
              FROM terminal_logins l LEFT JOIN users u ON u.id = l.updated_by
             WHERE l.tenant_id = %s""", (user["tenant_id"],))
        saved = {r[0]: r for r in cur.fetchall()}
    finally:
        conn.close()

    def iso(v):
        return v.isoformat() if v else None

    def row(meta: dict, r) -> dict:
        out = dict(meta, saved=r is not None)
        if r:
            pending = r[7] is not None and (r[8] is None or r[7] > r[8])
            out.update(username=r[3], notes=r[4], updated_at=iso(r[5]), updated_by=r[6],
                       test_pending=pending, last_used_at=iso(r[8]), last_ok=r[9], last_message=r[10])
        return out

    sites = [row(s, saved.get(s["site"])) for s in SITES]
    for key, r in sorted(saved.items()):
        if key not in SITE_KEYS:
            sites.append(row({"site": key, "label": r[1] or key, "url": r[2] or "", "terminals": [],
                              "note": "Saved for reference; nothing signs in here yet.", "other": True}, r))
    return {"key_ok": bool(os.getenv("TERMINAL_LOGINS_KEY", "").strip()), "sites": sites}


@router.put("/terminal-logins/{site}")
def save_login(site: str, body: LoginIn, user: dict = Depends(_admin)):
    _check_site(site)
    username = body.username.strip()
    if not username:
        raise HTTPException(status_code=422, detail="Username is required")
    other = site not in SITE_KEYS
    label = ((body.label or "").strip() or None) if other else None
    url = ((body.login_url or "").strip() or None) if other else None
    if other and not label:
        raise HTTPException(status_code=422, detail="Give the site a name")
    password = body.password or ""
    enc = _fernet().encrypt(password.encode()).decode() if password else None

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM terminal_logins WHERE tenant_id = %s AND site = %s",
                    (user["tenant_id"], site))
        existing = cur.fetchone()
        if existing:
            cur.execute("""
                UPDATE terminal_logins
                   SET username = %s, notes = %s, label = COALESCE(%s, label), login_url = COALESCE(%s, login_url),
                       password_enc = COALESCE(%s, password_enc),
                       updated_at = now(), updated_by = %s,
                       -- a new password invalidates the last sign-in result
                       last_ok = CASE WHEN %s THEN NULL ELSE last_ok END,
                       last_message = CASE WHEN %s THEN NULL ELSE last_message END
                 WHERE id = %s""",
                        (username, body.notes, label, url, enc, user["sub"],
                         enc is not None, enc is not None, existing[0]))
        else:
            if not enc:
                raise HTTPException(status_code=422, detail="Password is required")
            cur.execute("""
                INSERT INTO terminal_logins (tenant_id, site, label, login_url, username, password_enc, notes, updated_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                        (user["tenant_id"], site, label, url, username, enc, body.notes, user["sub"]))
        # resource_id is a uuid column (a text id there aborts the transaction), so the site goes in details.
        audit(conn, user["tenant_id"], user["sub"], "save", "terminal_login", None,
              {"site": site, "username": username, "password_changed": enc is not None})
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@router.delete("/terminal-logins/{site}")
def remove_login(site: str, user: dict = Depends(_admin)):
    _check_site(site)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM terminal_logins WHERE tenant_id = %s AND site = %s RETURNING username",
                    (user["tenant_id"], site))
        r = cur.fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="No login saved for that site")
        audit(conn, user["tenant_id"], user["sub"], "remove", "terminal_login", None, {"site": site, "username": r[0]})
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@router.post("/terminal-logins/{site}/test")
def test_login(site: str, user: dict = Depends(_admin)):
    """Ask tms-empties to sign in once (it polls every 30 s) and report back."""
    if site not in SITE_KEYS:
        raise HTTPException(status_code=422, detail="TMS doesn't sign in to that site")
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE terminal_logins SET test_requested_at = now() WHERE tenant_id = %s AND site = %s",
                    (user["tenant_id"], site))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Save a login first")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}
