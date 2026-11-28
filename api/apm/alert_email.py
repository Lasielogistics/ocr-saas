"""The TMS alert email: one format for every terminal watchlist.

Subject (built to be scanned in an inbox and matched by Outlook rules):

    [TMS Alert] Ready for appointment — EGSU9257378 · APM Pier 400
    [TMS Alert · Action needed] Hold added (+2 more) — TGHU1234567 · ITS

Body, top to bottom: headline, what changed (each with its severity), what to do next,
container details (supplied by the terminal's watchlist), a link to the TMS page, and a
footer saying why the mail was sent, how to stop it, and the event IDs for tracing.

Sent as HTML with a plain-text twin (SMTP fallback sends both). Machine-readable
X-TMS-* headers carry terminal, container and event kinds so rules and scripts never
have to parse the subject.

Identical copies live in api/apm/ and api/its/ -- each container mounts only its own
folder. Keep them in sync.
"""

import datetime as dt
import html
import os

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo(os.getenv("TMS_TZ", "America/Los_Angeles"))
except Exception:  # no tzdata in the image
    LOCAL_TZ = dt.timezone(dt.timedelta(hours=-8))

TMS_URL = os.getenv("TMS_PUBLIC_URL", "https://tms.lasielogistics.com").rstrip("/")
PREFIX = "[TMS Alert]"
PREFIX_ACTION = "[TMS Alert · Action needed]"

# kind -> (short headline for the subject, what to do next). Kinds not listed fall back
# to the event's own message and no advice -- a new kind never breaks an email.
KINDS = {
    # APM TERMPoint
    "ready":           ("Ready for appointment", "Book a pickup appointment. The TERMPoint TMS page can auto-book a slot."),
    "not_ready":       ("No longer ready", "Hold off dispatching. The watchlist keeps checking and will email when it is ready again."),
    "appt_new":        ("Appointment booked", "Make sure a driver and chassis are assigned for the slot."),
    "appt_moved":      ("Appointment moved", "Tell the assigned driver about the new time."),
    "appt_status":     ("Appointment status changed", "Check the new status in TERMPoint; rebook if it was declined."),
    "appt_gone":       ("Appointment cancelled or completed", "If the pickup did not happen, rebook the appointment."),
    "warning_new":     ("New terminal warning", "Check the terminal warning with the terminal or broker; it may block the gate transaction."),
    "warning_cleared": ("Terminal warning cleared", None),
    "lfd_soon":        ("Last free day soon", "Pick up before the last free day or storage/demurrage charges start."),
    "removed":         ("Taken off watchlist", None),
    # ITS
    "available":       ("Available for pickup", "Dispatch a driver and book the ITS appointment."),
    "unavailable":     ("No longer available", "Hold off dispatching until the hold below is cleared."),
    "hold_added":      ("Hold added", "Contact the customs broker or shipping line to get the hold released."),
    "hold_released":   ("Hold released", None),
    "spot_problem":    ("Terminal reports a problem", "Call the terminal before sending a driver."),
    "dwell_lfd_soon":  ("Dwell-fee last free day soon", "Pick up before the dwell-fee last free day to avoid dwell fees."),
    "demurrage":       ("Demurrage owed", "Charges are accruing: arrange payment and pickup."),
    "delivered":       ("Delivered", None),
}
# Which change leads the subject when several arrive together: most urgent first.
PRIORITY = ["lfd_soon", "dwell_lfd_soon", "demurrage", "hold_added", "spot_problem", "unavailable",
            "not_ready", "appt_gone", "warning_new", "ready", "available", "appt_new", "appt_moved",
            "appt_status", "hold_released", "warning_cleared", "delivered", "removed"]
LEVEL = {"attention": ("Needs attention", "#b35c00", "#fff4e5"),
         "good":      ("Good news",       "#0f5132", "#e8f5ee"),
         "info":      ("For information", "#1e2a38", "#eef1f5")}


def _rank(e):
    k = e.get("kind")
    return PRIORITY.index(k) if k in PRIORITY else len(PRIORITY)


def now_local():
    return dt.datetime.now(LOCAL_TZ)


def render(*, terminal, container, events, details, page, reason, refs=(), note=None):
    """Build the alert email.

    terminal  short terminal name for the subject, e.g. "APM Pier 400" or "ITS"
    container container number
    events    [{"kind", "level", "message"}] -- the changes, any order
    details   [(label, value)] container facts; empty values are skipped
    page      path of the TMS page to link, e.g. "/termpoint.html"
    reason    why this person got it, e.g. "Email is ticked for this container on the APM watchlist"
    refs      event IDs, printed small in the footer for tracing
    note      optional extra line under the headline (e.g. "This is a test")

    Returns (subject, text, html, headers).
    """
    events = sorted(events, key=_rank)
    lead = events[0]
    head = KINDS.get(lead.get("kind"), (None, None))[0] or lead.get("message", "Update")
    more = f" (+{len(events) - 1} more)" if len(events) > 1 else ""
    action = any(e.get("level") == "attention" for e in events)
    subject = f"{PREFIX_ACTION if action else PREFIX} {head}{more} — {container} · {terminal}"
    if len(subject) > 180:
        subject = subject[:177] + "..."

    advice, seen = [], set()
    for e in events:
        tip = KINDS.get(e.get("kind"), (None, None))[1]
        if tip and tip not in seen:
            advice.append(tip)
            seen.add(tip)
    facts = [(k, str(v)) for k, v in details if v not in (None, "", [], "—")]
    sent = now_local()
    stamp = sent.strftime("%a %b %d, %Y %I:%M %p %Z").replace(" 0", " ")
    link = TMS_URL + page
    headline = f"{head}{more} — {container} at {terminal}"

    # ── Plain text ────────────────────────────────────────────────────────────
    t = [headline, ""]
    if note:
        t += [note, ""]
    t.append("WHAT CHANGED")
    for e in events:
        t.append(f"  [{LEVEL.get(e.get('level'), LEVEL['info'])[0]}] {e.get('message')}")
    if advice:
        t += ["", "WHAT TO DO"] + [f"  - {a}" for a in advice]
    if facts:
        width = max(len(k) for k, _ in facts)
        t += ["", "CONTAINER DETAILS"] + [f"  {k.ljust(width)}  {v}" for k, v in facts]
    t += ["", f"Open in the TMS: {link}", "", "--",
          f"Sent by TMS Alerts on {stamp}.",
          f"You received this because: {reason}. To stop, untick Email on that row or change the address under Notification settings.",
          ]
    if refs:
        t.append("Ref: " + ", ".join(str(r) for r in refs))
    text = "\n".join(t) + "\n"

    # ── HTML (inline styles only: Outlook ignores <style> blocks in places) ───
    esc = lambda s: html.escape(str(s), quote=True)
    color, bg = LEVEL["attention"][1:] if action else LEVEL.get(lead.get("level"), LEVEL["info"])[1:]
    rows = "".join(
        f'<tr><td style="padding:6px 12px 6px 0;color:#6c757d;white-space:nowrap;vertical-align:top">{esc(k)}</td>'
        f'<td style="padding:6px 0;color:#1e2a38">{esc(v)}</td></tr>' for k, v in facts)
    changes = "".join(
        f'<tr><td style="padding:5px 10px 5px 0;vertical-align:top;white-space:nowrap">'
        f'<span style="display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:600;'
        f'color:{LEVEL.get(e.get("level"), LEVEL["info"])[1]};background:{LEVEL.get(e.get("level"), LEVEL["info"])[2]}">'
        f'{esc(LEVEL.get(e.get("level"), LEVEL["info"])[0])}</span></td>'
        f'<td style="padding:5px 0;color:#1e2a38">{esc(e.get("message"))}</td></tr>' for e in events)
    section = lambda title: (f'<div style="margin:22px 0 8px;font-size:11px;font-weight:700;letter-spacing:.06em;'
                             f'color:#6c757d;text-transform:uppercase">{esc(title)}</div>')
    body = f"""<!DOCTYPE html><html><body style="margin:0;padding:0;background:#f4f5f7">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f5f7;padding:20px 0">
<tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:8px;overflow:hidden;font-family:Segoe UI,Arial,sans-serif;font-size:14px;line-height:1.45">
<tr><td style="background:#1e2a38;color:#ffffff;padding:12px 20px;font-size:13px;font-weight:600">TMS Alerts · {esc(terminal)}</td></tr>
<tr><td style="background:{bg};border-left:5px solid {color};padding:16px 20px">
<div style="font-size:18px;font-weight:700;color:{color}">{esc(head)}{esc(more)}</div>
<div style="font-size:15px;color:#1e2a38;margin-top:2px">Container <b style="font-family:Consolas,monospace;letter-spacing:.03em">{esc(container)}</b> at {esc(terminal)}</div>
{f'<div style="margin-top:8px;color:#555">{esc(note)}</div>' if note else ''}
</td></tr>
<tr><td style="padding:4px 20px 20px">
{section("What changed")}<table role="presentation" cellpadding="0" cellspacing="0">{changes}</table>
{(section("What to do") + '<ul style="margin:0;padding-left:20px;color:#1e2a38">' + "".join(f'<li style="margin:3px 0">{esc(a)}</li>' for a in advice) + '</ul>') if advice else ''}
{(section("Container details") + f'<table role="presentation" cellpadding="0" cellspacing="0" style="font-size:13px">{rows}</table>') if facts else ''}
<div style="margin-top:22px"><a href="{esc(link)}" style="display:inline-block;background:#0d6efd;color:#ffffff;text-decoration:none;padding:9px 16px;border-radius:6px;font-weight:600">Open in the TMS</a></div>
</td></tr>
<tr><td style="border-top:1px solid #e9ecef;padding:14px 20px;font-size:11px;color:#8a94a3;line-height:1.5">
Sent by TMS Alerts on {esc(stamp)}.<br>
You received this because: {esc(reason)}. To stop, untick Email on that row or change the address under Notification settings.
{f'<br>Ref: {esc(", ".join(str(r) for r in refs))}' if refs else ''}
</td></tr>
</table></td></tr></table></body></html>"""

    headers = {
        "X-TMS-Alert": "1",
        "X-TMS-Terminal": terminal,
        "X-TMS-Container": container,
        "X-TMS-Kinds": ",".join(dict.fromkeys(e.get("kind") or "update" for e in events)),
        "X-TMS-Level": "attention" if action else (lead.get("level") or "info"),
    }
    return subject, text, body, headers
