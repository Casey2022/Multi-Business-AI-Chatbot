"""booking_email.py: telling the business that a booking or request came in.

Until 2026-12-29 a finished booking went to the database, and to Google
Calendar when a business has one. Miller Funeral has none, so a family was
told "I've passed on your request" and nobody at Miller was told anything:
somebody had to open the portal and look.

The owner lists who hears about it on Settings (`booking.notify_email`).
Each address gets its own email, in the background, tried three times. What
happened is kept on the appointment (`owner_email`), and the operator gets
an alert when it didn't go out. A demo copy never sends one (its visitor
could type in anybody's address), and neither does an eval.

The email holds what the customer told us, because whoever is on duty has
to be able to act on it from a phone. The subject line doesn't: it shows on
lock screens. The log has neither.
"""

import json
import logging
import threading
import time
from email.message import EmailMessage

log = logging.getLogger("booking_email")

FIELD = "booking.notify_email"
MAX_ADDRESSES = 5
RETRY_AFTER = (5, 30)        # seconds before the second and third try

SENT, SENDING, FAILED = "sent", "sending", "failed"


def parse(raw):
    """(addresses, error) from the Settings box: commas, spaces or lines."""
    import support
    found = []
    for part in (raw or "").replace(",", " ").replace(";", " ").split():
        if not support.looks_like_email(part):
            return None, f"{part[:60]!r} isn't an email address"
        if part.lower() not in [a.lower() for a in found]:
            found.append(part)
    if len(found) > MAX_ADDRESSES:
        return None, f"at most {MAX_ADDRESSES} addresses"
    return found, None


def addresses(config):
    value = (config.get("booking") or {}).get("notify_email") or []
    return [value] if isinstance(value, str) else list(value)


def _one_line(text):
    return " ".join(str(text or "").split())


def compose(business, appt, config, link=None):
    """(subject, body) for one appointment row."""
    from datetime import datetime
    from config import question_labels, humanize
    from scheduler import PHONE_SLOT_KEY
    noun = _one_line((config.get("booking") or {}).get("noun", "appointment"))
    service = _one_line(appt["service"])
    when = datetime.strptime(appt["datetime"], "%Y-%m-%d %H:%M").strftime(
        "%A, %B %-d at %-I:%M %p")
    details = json.loads(appt.get("details") or "{}")
    # A text or a call comes from a number; a web chat from a random id.
    number = details.pop(PHONE_SLOT_KEY, None) or (
        appt["phone"] if str(appt["phone"]).startswith("+") else None)
    labels = question_labels(config)
    lines = [f"A new {noun} came in through your assistant.", "",
             f"Name: {appt.get('customer_name') or 'not given'}",
             f"Phone: {number or 'not given (their chat is in the portal)'}",
             f"For: {service}",
             f"When: {when}"]
    lines += [f"{labels.get(key) or humanize(key)}: {value}"
              for key, value in details.items() if value]
    lines += ["", "It's on your calendar." if appt.get("sync_status") == "synced" else
              "It isn't on a calendar, so please confirm the time with them."]
    if link:
        lines += ["", f"Open it: {link}"]
    lines += ["", f"You get these because this address is on {_one_line(business['name'])}'s "
                  "Settings page in Answerwick. Take it off there to stop them."]
    return f"New {noun}: {service}, {when}", "\n".join(lines)


def booked(appointment_id, business_id, config, link=None, background=True):
    """Tell the business. Never raises: the booking is already saved."""
    try:
        import db
        import usage
        business = db.get_business_by_id(business_id)
        to = addresses(config)
        if not business or business.get("is_demo") or usage.eval_run() or not to:
            return
        db.set_owner_email(appointment_id, SENDING)
        subject, body = compose(business, db.get_appointment(appointment_id), config, link)
        args = (appointment_id, business, to, subject, body)
        if background:
            threading.Thread(target=_send, args=args, daemon=True).start()
        else:
            _send(*args)
    except Exception as e:
        log.warning("Couldn't email about appointment %s (%s)", appointment_id,
                    type(e).__name__)
        _failed(appointment_id, business_id)


def _send(appointment_id, business, to, subject, body):
    import db
    import support
    left = list(to)
    for wait in (*RETRY_AFTER, None):
        left = [address for address in left if not _sent(address, subject, body, support)]
        if not left or wait is None:
            break
        time.sleep(wait)
    if left:
        log.warning("Appointment %s: %d of %d emails didn't go out",
                    appointment_id, len(left), len(to))
        _failed(appointment_id, business["id"])
    else:
        db.set_owner_email(appointment_id, SENT)
        log.info("Appointment %s: business emailed (%d)", appointment_id, len(to))


def _sent(address, subject, body, support):
    try:
        settings = support.smtp_settings()
        if not settings:
            return False
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, settings["from"], address
        msg.set_content(body)
        support.send_mail(msg, settings)
        return True
    except Exception as e:
        log.warning("A booking email failed (%s)", type(e).__name__)
        return False


def _failed(appointment_id, business_id):
    """Say so on the appointment, and to the operator: a customer is waiting
    for a call nobody knows to make."""
    try:
        import db
        import support
        db.set_owner_email(appointment_id, FAILED)
        business = db.get_business_by_id(business_id)
        support.file_request(
            None, business, f"{business['name']}: the email about a new booking didn't go "
            "out to everyone it should have. The customer may be waiting to hear back, so "
            "let the business know. The booking is saved under Appointments.",
            None, f"/admin/appointment/{appointment_id}", None, background=False)
    except Exception as e:
        log.warning("Couldn't report the email about appointment %s (%s)",
                    appointment_id, type(e).__name__)
