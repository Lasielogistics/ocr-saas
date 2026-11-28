"""Send mail through Microsoft Graph (app-only, client credentials) instead of SMTP.

Microsoft 365 has SMTP AUTH switched off for the TMS mailbox and is retiring it anyway, so
watchlist email goes out through Graph's sendMail. Needs an Azure app registration with the
*application* permission Mail.Send, admin-consented, and these environment variables:

    GRAPH_TENANT_ID      Directory (tenant) ID
    GRAPH_CLIENT_ID      Application (client) ID
    GRAPH_CLIENT_SECRET  a client secret value
    GRAPH_SENDER         mailbox to send as (defaults to SMTP_USER)

Mail.Send as an application permission can send as ANY mailbox in the tenant. Limit it to
the one sender with an Exchange application access policy or RBAC for Applications.

Identical copies live in api/apm/ and api/its/ -- each container mounts only its own folder.
Keep them in sync.
"""

import base64
import json
import os
import re
import threading
import time

import requests

GRAPH = "https://graph.microsoft.com/v1.0"
_lock = threading.Lock()
_token = {"value": None, "exp": 0}


def configured():
    return all(os.getenv(k) for k in ("GRAPH_TENANT_ID", "GRAPH_CLIENT_ID", "GRAPH_CLIENT_SECRET")) and bool(sender())


def sender():
    return os.getenv("GRAPH_SENDER") or os.getenv("SMTP_USER") or ""


class GraphMailError(Exception):
    pass


def _get_token():
    with _lock:
        if _token["value"] and time.time() < _token["exp"] - 120:
            return _token["value"]
        r = requests.post(
            f"https://login.microsoftonline.com/{os.getenv('GRAPH_TENANT_ID')}/oauth2/v2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": os.getenv("GRAPH_CLIENT_ID"),
                "client_secret": os.getenv("GRAPH_CLIENT_SECRET"),
                "scope": "https://graph.microsoft.com/.default",
            },
            timeout=20,
        )
        if r.status_code != 200:
            try:
                err = r.json()
                code = (err.get("error_codes") or [None])[0]
                desc = err.get("error_description", "").split("\r\n")[0]
            except ValueError:
                code, desc = None, r.text[:200]
            # The usual suspects, in words someone can act on.
            hints = {7000215: "the client secret is wrong (use the secret's Value, not its ID)",
                     7000222: "the client secret has expired",
                     700016: "the client ID is not found in this tenant",
                     90002: "the tenant ID is wrong"}
            raise GraphMailError("Microsoft sign-in failed: " + hints.get(code, desc or f"HTTP {r.status_code}"))
        body = r.json()
        _token.update(value=body["access_token"], exp=time.time() + int(body.get("expires_in", 3600)))
        return _token["value"]


def _roles(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("roles") or []
    except Exception:
        return []


def check():
    """(ok, note) -- signs in and confirms Mail.Send was actually granted, without sending."""
    if not configured():
        return False, "Email is not set up on the server yet (Microsoft Graph app details are missing)."
    try:
        roles = _roles(_get_token())
    except GraphMailError as e:
        return False, str(e)[:200]
    except requests.RequestException as e:
        return False, f"Microsoft sign-in could not be reached: {e}"[:200]
    if "Mail.Send" not in roles:
        return False, ("The Azure app signs in but has no Mail.Send permission yet: add it as an "
                       "Application permission and click 'Grant admin consent'.")
    return True, ""


def send(to, subject, text, html=None, headers=None):
    """Send a message. `to` may hold several addresses separated by , or ;

    With `html` the HTML is the body (Graph takes one body; `text` is then unused).
    `headers` are extra internet headers; Graph only accepts names starting with X-
    and at most five of them."""
    addrs = [a.strip() for a in re.split(r"[;,]", to or "") if a.strip()]
    if not addrs:
        raise GraphMailError("no recipient address")
    message = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": html} if html else {"contentType": "Text", "content": text},
        "toRecipients": [{"emailAddress": {"address": a}} for a in addrs],
    }
    extra = [{"name": k, "value": str(v)[:900]} for k, v in (headers or {}).items()
             if k.lower().startswith("x-")][:5]
    if extra:
        message["internetMessageHeaders"] = extra
    r = requests.post(
        f"{GRAPH}/users/{sender()}/sendMail",
        headers={"Authorization": f"Bearer {_get_token()}", "Content-Type": "application/json"},
        json={"message": message, "saveToSentItems": True},
        timeout=30,
    )
    if r.status_code != 202:
        try:
            err = r.json().get("error", {})
            msg = f"{err.get('code')}: {err.get('message')}"
        except ValueError:
            msg = r.text[:200]
        if r.status_code == 403:
            msg = ("Graph refused to send as " + sender() + " -- check Mail.Send consent and any "
                   "application access policy. " + msg)
        raise GraphMailError(f"Graph sendMail failed (HTTP {r.status_code}): {msg}"[:300])
