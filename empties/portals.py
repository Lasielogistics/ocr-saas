"""Signing in to terminal portals with the logins saved on ui/terminal_logins.html.

Passwords come from the terminal_logins table, Fernet-encrypted with TERMINAL_LOGINS_KEY.
They are decrypted only in memory here, typed into the portal's sign-in form, and never
logged, stored or put in an error message.

The logins are the same ones dispatch uses, so some portals may sign a dispatcher out when
this signs in. Keep sign-ins rare (tests on request; schedule captures at most hourly).

After a successful test sign-in the landing page is saved under
<captures>/_portals/<site>/ (screenshot + list of links) so the schedule page inside the
portal can be found and a capture added for it.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from pathlib import Path

ROOT = Path(os.getenv("CAPTURE_DIR", "/captures"))
TZ_NAME = "America/Los_Angeles"
# Pier Trucker refuses to work without browser location; use the Port of Los Angeles.
PORT_LA = {"latitude": 33.7406, "longitude": -118.2720}

MFA_RE = re.compile(r"verification code|one[- ]time (pass)?code|security code|authenticator app|enter the code|two[- ]factor|2fa", re.I)
ERR_SEL = (".validation-summary-errors, .field-validation-error, .text-danger, .alert-danger, .alert-error, "
           "#input-error, .kc-feedback-text, .x-message-box .x-window-text, .error-message, [role=alert], .alert")


def fernet():
    from cryptography.fernet import Fernet
    key = os.getenv("TERMINAL_LOGINS_KEY", "").strip()
    if not key:
        raise RuntimeError("TERMINAL_LOGINS_KEY is not set for tms-empties")
    return Fernet(key.encode())


def get_login(conn, site):
    """(username, password) for a site, or None. Single-tenant: newest row wins."""
    cur = conn.cursor()
    cur.execute("SELECT username, password_enc FROM terminal_logins WHERE site = %s ORDER BY updated_at DESC LIMIT 1",
                (site,))
    r = cur.fetchone()
    if not r:
        return None
    try:
        return r[0], fernet().decrypt(r[1].encode()).decode()
    except Exception as e:
        raise RuntimeError(f"can't read the saved password ({type(e).__name__}); save it again") from None


def scrub(msg, login):
    """Belt and braces: a password must never reach the page, the DB or the log."""
    if login and login[1]:
        msg = msg.replace(login[1], "•••")
    return msg


def record(conn, site, ok, message):
    conn.cursor().execute("""UPDATE terminal_logins SET last_used_at = now(), last_ok = %s, last_message = %s
                              WHERE site = %s""", (ok, (message or "")[:500], site))
    conn.commit()


# ── Per-site sign-in forms ────────────────────────────────────────────────────
# Each: open the sign-in page and submit. Success is judged afterwards by is_in().

def _piertrucker(page, user, pw):
    page.goto("https://piertrucker.com/account/login", wait_until="domcontentloaded", timeout=45000)
    page.fill("#MainContent_Email", user)
    page.fill("#MainContent_Password", pw)
    page.click("#MainContent_btnLogin")


def _fenix(page, user, pw):
    page.goto("https://portal.fenixmarineservices.com", wait_until="domcontentloaded", timeout=45000)
    page.get_by_role("button", name="Login").click(timeout=20000)
    for _ in range(60):   # a still-valid Fenix session skips the password form
        if "/defalutmain" in page.url:
            return
        if page.locator("#username").count():
            break
        page.wait_for_timeout(500)
    page.fill("#username", user)
    page.fill("#password", pw)
    tnc = page.locator("#toggle-tnc")
    if tnc.count() and not tnc.is_checked():
        tnc.check(force=True)
    page.click("#kc-login")


def _etslink(page, user, pw):
    page.goto("https://www.etslink.com/", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_selector("input[name=PI_LOGIN_ID]", timeout=30000)
    page.fill("input[name=PI_LOGIN_ID]", user)
    page.fill("input[name=PI_PASSWORD]", pw)
    page.press("input[name=PI_PASSWORD]", "Enter")


def _yti(page, user, pw):
    """YTI Lynx (lynx.yti.com): plain username/password form, no human check."""
    page.goto("https://lynx.yti.com/Login.aspx", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_selector("#username", timeout=30000)
    page.fill("#username", user)
    page.fill("#password", pw)
    page.click("#login-submit-btn")


def _portsamerica(page, user, pw):
    page.goto("https://tosportal.portsamerica.com/", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_selector("#UserName", timeout=30000)
    page.fill("#UserName", user)
    page.fill("#Password", pw)
    page.click("#btnLogonSubmit")


def _emodal(page, user, pw):
    page.goto("https://ecp2.emodal.com/", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_selector("#Username", timeout=30000)
    page.fill("#Username", user)
    page.click("#btnNext")
    page.wait_for_selector("input[type=password]:visible", timeout=30000)
    page.fill("input[type=password]:visible", pw)
    page.locator("button[type=submit]:visible, input[type=submit]:visible").first.click()


def _tideworks(base):
    """Tideworks Forecast (PCT, Pier A): one account per terminal."""
    def sign(page, user, pw):
        page.goto(base + "default.do", wait_until="domcontentloaded", timeout=45000)
        if "/home/" in page.url:   # session still good
            return
        page.wait_for_selector("#j_username", timeout=30000)
        page.fill("#j_username", user)
        page.fill("#j_password", pw)
        page.click("#signIn")
    return sign


def _its(page, user, pw):
    """ITS TMS. The site sits behind a Cloudflare challenge; if it is showing, report that
    plainly rather than trying to get round it."""
    page.goto("https://tms.itslb.com/tms2/Account/Login", wait_until="domcontentloaded", timeout=45000)
    for _ in range(30):
        if page.locator("input[type=password]").count():
            break
        page.wait_for_timeout(500)
    else:
        if "moment" in page.title().lower() or page.locator("input[name=cf-turnstile-response]").count():
            raise RuntimeError("ITS's Cloudflare human check blocks automated sign-in")
        raise RuntimeError("ITS sign-in page did not show a password box")
    page.locator("input[type=text]:visible, input[type=email]:visible").first.fill(user)
    page.locator("input[type=password]:visible").first.fill(pw)
    page.locator("button[type=submit]:visible, input[type=submit]:visible").first.click()


TIDEWORKS = {"tw_pct": "https://pct.tideworks.com/fc-PCT/", "tw_piera": "https://piera.tideworks.com/fc-PA/"}

FORMS = {"tw_pct": _tideworks(TIDEWORKS["tw_pct"]), "tw_piera": _tideworks(TIDEWORKS["tw_piera"]),
         "its": _its, "piertrucker": _piertrucker, "fenix": _fenix, "etslink": _etslink,
         "portsamerica": _portsamerica, "emodal": _emodal, "yti": _yti}


def is_in(site, page):
    """True once the browser is past the sign-in page."""
    url = page.url
    pw_visible = page.locator("input[type=password]:visible").count() > 0
    if site == "piertrucker":
        return "/account/login" not in url.lower() and not pw_visible
    if site == "fenix":
        return "portal.fenixmarineservices.com/apptmt-app" in url and ":8443" not in url and not pw_visible
    if site == "portsamerica":
        return "/logon" not in url.lower() and not pw_visible
    if site == "yti":
        return "lynx.yti.com" in url and "login.aspx" not in url.lower() and not pw_visible
    if site == "emodal":
        return url.startswith("https://ecp2.emodal.com") and not pw_visible
    return not pw_visible   # etslink: single-page app, the form just goes away


def new_context(browser, ua, storage_state=None):
    return browser.new_context(viewport={"width": 1366, "height": 900}, user_agent=ua, locale="en-US",
                               timezone_id=TZ_NAME, geolocation=PORT_LA, permissions=["geolocation"],
                               storage_state=storage_state)


def sign_in(ctx, site, user, pw, wait_s=30):
    """Sign in on a fresh page. Returns (ok, message, page)."""
    page = ctx.new_page()
    FORMS[site](page, user, pw)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        page.wait_for_timeout(1500)
        try:
            if is_in(site, page):
                try:
                    page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    pass
                return True, "Signed in", page
            body = page.inner_text("body", timeout=5000)
        except Exception:
            continue   # navigating
        if MFA_RE.search(body):
            return False, "The site asks for a verification code, so TMS can't sign in on its own", page
        errs = [t.strip() for t in page.locator(ERR_SEL).filter(visible=True).all_inner_texts() if t.strip()]
        if errs and time.time() > deadline - wait_s + 4:   # give the page a moment before trusting an error
            return False, "The site said: " + " / ".join(dict.fromkeys(errs))[:300], page
    return False, f"Still on the sign-in page after {wait_s} s", page


def save_landing(site, page):
    """Screenshot + links of the page reached after signing in (to find the schedule pages)."""
    d = ROOT / "_portals" / site
    d.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    page.screenshot(path=str(d / f"{stamp}-landing.jpg"), full_page=True, type="jpeg", quality=70)
    links = page.evaluate("""() => [...document.querySelectorAll('a,[role=menuitem],button')]
        .map(a => ({text: (a.innerText || '').trim().slice(0, 80), href: a.href || ''}))
        .filter(a => a.text || a.href)""")
    (d / f"{stamp}-landing.json").write_text(json.dumps({"url": page.url, "title": page.title(), "links": links}, indent=1))


def pending_tests(conn):
    cur = conn.cursor()
    cur.execute("""SELECT site FROM terminal_logins
                    WHERE test_requested_at IS NOT NULL
                      AND (last_used_at IS NULL OR test_requested_at > last_used_at)""")
    return [r[0] for r in cur.fetchall() if r[0] in FORMS]


def run_tests(conn, sites, ua, log):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-dev-shm-usage"])
        try:
            for site in sites:
                started = time.time()
                login = None
                try:
                    login = get_login(conn, site)
                    if not login:
                        continue
                    ctx = new_context(browser, ua)
                    try:
                        ok, msg, page = sign_in(ctx, site, *login)
                        if ok:
                            save_landing(site, page)
                    finally:
                        ctx.close()
                except Exception as e:
                    ok, msg = False, f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
                msg = scrub(msg, login)
                record(conn, site, ok, msg)
                log(f"sign-in test {site:<12} {'ok' if ok else 'FAILED'} {time.time() - started:.1f}s {'' if ok else msg}")
        finally:
            browser.close()
