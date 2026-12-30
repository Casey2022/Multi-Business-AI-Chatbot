#!/usr/bin/env python3
"""booking_email_test.py: the business is told about a new booking.

Run it:  python3 booking_email_test.py

Until 2026-12-29 a finished booking was saved and nobody was told, and a web
customer who was promised a call was never asked for a number. Held here:
- a booking made through the real chat endpoint emails each address on the
  owner's Settings page, with what someone needs to call back;
- the subject has nothing the customer told us but the service and time;
- a demo copy and an eval never send one, and a demo doesn't inherit the
  real business's addresses;
- an email that fails is tried again, only to whoever missed it, and then
  shown on the appointment and to the operator; the booking stands;
- the number to call back: asked for, checked, kept, not asked of a texter;
- a business with no opening hours takes requests on a demo too.
No network: the mail server, extractor and date parser are fakes.
"""

import json
import logging
import os
import re
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update(SECRET_KEY="b" * 64, COOKIE_SECURE="false",
                  ANTHROPIC_API_KEY="fake", VOYAGE_API_KEY="fake")
for name in ("ADMIN_EMAIL", "STRIPE_SECRET_KEY", "SUPPORT_ALERT_EMAIL", "DATA_DIR", "USAGE_EVAL"):
    os.environ.pop(name, None)

import db
db.DB_PATH = Path(tempfile.mkdtemp(prefix="booking_email_test_")) / "test.db"
import vector_boot
vector_boot.run_in_subprocess = lambda *a, **k: None
logging.disable(logging.CRITICAL)

import app as app_module
import booking_email
import calendar_sync
import demo
import scheduler
import support
import usage
from config import load_config

os.environ.update(SMTP_HOST="smtp.test", SMTP_USER="u", SMTP_PASSWORD="p",
                  SMTP_FROM="Answerwick <support@answerwick.test>")
os.environ.pop("SUPPORT_ALERT_EMAIL", None)
app = app_module.app
MILLER = db.get_business_by_slug("miller_funeral")
FIELD = booking_email.FIELD
PASSED, FAILED, SENT = [], [], []
REFUSE = []            # addresses the fake mail server refuses, once each
booking_email.RETRY_AFTER = (0, 0)
scheduler.parse_datetime = lambda text, config: (
    "2030-01-08 10:00" if "tuesday" in text.lower() else None)


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          + (f"\n         {detail}" if detail and not condition else ""))


def heading(text):
    print(f"\n{text}\n" + "-" * len(text))


class FakeSMTP:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self): pass
    def login(self, *a): pass
    def send_message(self, msg):
        if msg["To"] in REFUSE:
            REFUSE.remove(msg["To"])
            raise OSError("refused")
        SENT.append(msg)


support.SMTP = FakeSMTP


def settle():
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon:
            t.join(timeout=5)


def book(business, session, phone="(585) 555-0142"):
    """Say yes at the read-back, through the chat page's own endpoint."""
    SENT.clear()
    db.set_state(session, business["id"], "confirming", pending={
        "service": "pre-planning consultation", "customer_name": "Pat Jordan",
        "phone_number": phone, "datetime": "Tuesday at 10",
        "datetime_parsed": "2030-01-08 10:00", "location": "Miller of Victor"})
    r = app.test_client().post(f"/webchat/{business['slug']}",
                               json={"message": "yes", "session_id": session})
    settle()
    rows = [a for a in db.get_appointments(business["id"]) if a["phone"] == session]
    return r, dict(rows[-1]) if rows else None


def login(email):
    client = app.test_client()
    page = client.get("/admin/login").get_data(as_text=True)
    token = re.search(r'name="_csrf_token" value="([^"]+)"', page).group(1)
    client.post("/admin/login", data={"_csrf_token": token, "email": email,
                                      "password": "pw-for-tests-123"})
    with client.session_transaction() as s:
        return client, s.get("csrf_token")


def test_settings():
    heading("the owner says who hears about it")
    client, csrf = login("op@booking.test")
    url = f"/admin/business/{MILLER['id']}/settings"

    def save(text):
        client.post(url, data={"_csrf_token": csrf, FIELD: text})
        return booking_email.addresses(load_config(MILLER["config_path"], MILLER["id"]))

    check("nobody listed: the page says so",
          "Nobody is emailed yet" in client.get(url).get_data(as_text=True))
    both = ["front@miller.test", "night@miller.test"]
    check("two addresses are kept, a repeat isn't",
          save("front@miller.test, night@miller.test; FRONT@miller.test") == both)
    page = client.get(url).get_data(as_text=True)
    check("…and shown back", "front@miller.test, night@miller.test" in page)
    check("one that isn't an address: nothing changes", save("front@miller.test, bob") == both)
    check("six: nothing changes", save(" ".join(f"a{i}@x.test" for i in range(6))) == both)
    check("cleared: nobody", save("") == [])
    save(", ".join(both))


def test_email():
    heading("a booking emails them")
    r, appt = book(MILLER, "web_one")
    check("the customer gets the usual confirmation",
          r.status_code == 200 and "will call" in r.get_data(as_text=True), r.get_data(as_text=True))
    check("one email each", sorted(m["To"] for m in SENT)
          == ["front@miller.test", "night@miller.test"], [m["To"] for m in SENT])
    body, subject = SENT[0].get_content(), SENT[0]["Subject"]
    for what in ("Pat Jordan", "(585) 555-0142", "pre-planning consultation",
                 "Tuesday, January 8 at 10:00 AM", "Miller of Victor", "confirm the time"):
        check(f"it says {what!r}", what in body, body)
    check("…the number once, on the Phone line", body.count("555-0142") == 1, body)
    check("…with a link to the appointment",
          f"/admin/appointment/{appt['id']}" in body, body)
    check("the subject has the service and time, not the name or number",
          "consultation" in subject and "January 8" in subject
          and "Pat" not in subject and "555" not in subject, subject)
    check("the appointment records it", appt["owner_email"] == "sent", appt)
    client, _ = login("op@booking.test")
    check("…and its page shows it", "Emailed to you" in client.get(
        f"/admin/appointment/{appt['id']}").get_data(as_text=True))
    subject, body = booking_email.compose(
        MILLER, dict(appt, phone="web_x", details="{}", service="a\r\nBcc: x@y.test"),
        load_config(MILLER["config_path"], MILLER["id"]))
    check("a line break in the service can't add a header", "\n" not in subject and "\r" not in subject)
    check("no number given: says so, not the chat's random id",
          "Phone: not given" in body and "web_x" not in body, body)


def test_not_sent():
    heading("who never gets one")
    copy = demo.clone_template(MILLER["slug"])
    copy = db.get_business_by_id((copy["business"] if "business" in copy else copy)["id"])
    check("a demo copy doesn't inherit the staff's addresses",
          booking_email.addresses(load_config(copy["config_path"], copy["id"])) == [])
    db.set_config_override(copy["id"], FIELD, ["stranger@x.test"], updated_by="visitor")
    config = load_config(copy["config_path"], copy["id"])
    check("a demo of a business with no hours isn't told it's closed",
          not calendar_sync.is_enabled(config))
    config["calendar"]["scheduling"]["business_hours"] = {}
    check("…but hours set with every day off still are", calendar_sync.is_enabled(config))
    r, appt = book(copy, "web_demo")
    check("a demo's booking is saved and emails nobody, whatever is typed in",
          appt and not SENT and appt["owner_email"] is None, (appt, len(SENT)))
    real, usage._eval_run = usage._eval_run, True
    try:
        _, appt = book(MILLER, "web_eval")
        check("an eval emails nobody", appt and not SENT)
    finally:
        usage._eval_run = real


def test_failure():
    heading("an email that doesn't go out")
    before = len(db.list_support_requests())
    REFUSE[:] = ["night@miller.test"]
    _, appt = book(MILLER, "web_retry")
    check("refused once: tried again, and nobody gets it twice",
          sorted(m["To"] for m in SENT) == ["front@miller.test", "night@miller.test"]
          and appt["owner_email"] == "sent", [m["To"] for m in SENT])
    check("…and that's no alarm", len(db.list_support_requests()) == before)
    REFUSE[:] = ["night@miller.test"] * 3
    r, appt = book(MILLER, "web_fail")
    new = db.list_support_requests()
    check("refused every time: the booking stands and says so",
          "will call" in r.get_data(as_text=True) and appt["owner_email"] == "failed", appt)
    check("…and the operator is told once, without the customer's details",
          len(new) == before + 1 and "didn't go" in new[0]["message"]
          and "Pat" not in new[0]["message"] and "555" not in new[0]["message"], new[0])
    host = os.environ.pop("SMTP_HOST")
    try:
        _, appt = book(MILLER, "web_nomail")
        check("no mail server at all: failed, not silence", appt["owner_email"] == "failed")
    finally:
        os.environ["SMTP_HOST"] = host
    real, booking_email.compose = booking_email.compose, lambda *a, **k: 1 / 0
    try:
        r, appt = book(MILLER, "web_crash")
        check("a crash writing it: the customer still gets their confirmation",
              r.status_code == 200 and "will call" in r.get_data(as_text=True)
              and appt["owner_email"] == "failed", appt)
    finally:
        booking_email.compose = real


def test_number():
    heading("the number to call back")
    for said, want in [("585 555 0142", "(585) 555-0142"), ("+1 (585)555-0142", "(585) 555-0142"),
                       ("5855550142 after 5", "(585) 555-0142 after 5"),
                       ("585-555-0142 ext 12", "(585) 555-0142 ext 12"),
                       ("+44 20 7946 0958", "+44 20 7946 0958"),
                       ("555-0142", None), ("no thanks", None), ("", None)]:
        got = scheduler.clean_phone(said)
        check(f"{said!r} -> {want!r}", got == want, got)
    config = load_config(MILLER["config_path"], MILLER["id"])
    keys = [s["key"] for s in scheduler.get_slot_definitions(config)]
    check("Miller asks for it right after the name",
          keys[:3] == ["service", "customer_name", "phone_number"], keys)
    bob = load_config("config/bobs_plumbing.yaml")
    check("a business that hasn't asked for it doesn't",
          "phone_number" not in [s["key"] for s in scheduler.get_slot_definitions(bob)])
    own = json.loads(json.dumps(config["booking"]["extra_questions"])) + [
        {"key": "phone_number", "prompt": "Where can we ring you?"}]
    slots = [s for s in scheduler.get_slot_definitions(
        {**config, "booking": {**config["booking"], "extra_questions": own}})
        if s["key"] == "phone_number"]
    check("an owner's own phone question is asked once, in their words",
          [s["prompt"] for s in slots] == ["Where can we ring you?"], slots)

    real, scheduler.extract_booking_slots = scheduler.extract_booking_slots, lambda *a, **k: {}
    try:
        def start(session):
            db.set_state(session, MILLER["id"], "collecting", pending={
                "service": "pre-planning consultation", "customer_name": "Pat"})

        def say(session, text):
            reply = scheduler.handle_booking(session, text, config, MILLER["id"], channel="webchat")
            return reply, db.get_state(session, MILLER["id"])["pending"].get("phone_number")

        start("web_num")
        first, kept = say("web_num", "555-0142")
        check("a short one is asked for again, with why", "area code" in first and not kept, first)
        second, kept = say("web_num", "it's 555-0142")
        check("…in different words the second time", second != first and "ten digits" in second, second)
        third, kept = say("web_num", "I only have 555-0142")
        check("…and the third time it's taken as typed",
              kept == "I only have 555-0142" and "day and time" in third, (third, kept))
        start("+15855550142")
        reply, _ = say("+15855550142", "Tuesday at 10")
        check("someone texting isn't asked for the number they're texting from",
              "number" not in reply and "funeral home" in reply, reply)
        db.set_state("web_when", MILLER["id"], "collecting", pending={
            "service": "pre-planning consultation", "customer_name": "Pat",
            "phone_number": "(585) 555-0142"})
        reply, _ = say("web_when", "whenever suits")
        check("a time it can't read is said at once, not after more questions",
              "couldn't read that" in reply, reply)
    finally:
        scheduler.extract_booking_slots = real


def main():
    db.create_user("op@booking.test", "pw-for-tests-123", is_operator=True)
    test_settings()
    test_email()
    test_not_sent()
    test_failure()
    test_number()
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    for name in FAILED:
        print(f"  FAILED: {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
