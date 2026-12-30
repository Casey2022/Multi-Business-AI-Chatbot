#!/usr/bin/env python3
"""billing_test.py: what each business pays, through Stripe (billing.py).

Run it:  python3 billing_test.py

What has to hold (2026-12-15):
- the operator sets any monthly price from $0.50 (Stripe's smallest charge,
  so Miller's $1 test works) and an optional first-bill date; before it the
  service is free, and a date too close for Stripe means billed at sign-up,
  said in words rather than silently;
- checkout asks Stripe for exactly that: one monthly line at the business's
  price, the free period, the business's id on the session and on the
  subscription, the owner's email or the customer already on file;
- nobody signs up twice, a demo never signs up, and no price means no
  button;
- the webhook believes only what Stripe signed: no secret, a bad or stale
  signature, and the record doesn't change; an event handled once isn't
  handled again; an older subscription event arriving late is ignored;
  the $0 invoice that opens a free period isn't a payment; a demo's or
  unknown business's event changes nothing;
- a price changed after sign-up goes to Stripe from the next bill, and if
  Stripe refuses, nothing is saved here either;
- the pages: the operator sees every real business and sets terms; an owner
  sees only their own Billing page and can't set terms; a demo has none;
  only the Billing page lets a form end on Stripe's hosts.
No network: Stripe's API calls are fakes. The signature check is Stripe's
own library, fed payloads signed here the way Stripe signs them.
"""

import hashlib
import hmac
import html
import json
import logging
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update(SECRET_KEY="b" * 64, COOKIE_SECURE="false",
                  ANTHROPIC_API_KEY="fake", VOYAGE_API_KEY="fake")
os.environ.pop("ADMIN_EMAIL", None)
for name in ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "STRIPE_TAX", "SMTP_HOST", "DATA_DIR"):
    os.environ.pop(name, None)

import db
db.DB_PATH = Path(tempfile.mkdtemp(prefix="billing_test_")) / "test.db"
import vector_boot
vector_boot.run_in_subprocess = lambda *a, **k: None
logging.disable(logging.CRITICAL)

import app as app_module
import billing

app = app_module.app
PASSED, FAILED = [], []
CALLS = []          # every fake Stripe call: (name, args)
WHSEC = "whsec_test_secret_for_billing_test"


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          + (f"\n         {detail}" if detail and not condition else ""))


def heading(text):
    print(f"\n{text}\n" + "-" * len(text))


# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------

REFUSE = {"next": None}


def _fake(name, result):
    def call(*args):
        CALLS.append((name, args))
        if REFUSE["next"]:
            message, REFUSE["next"] = REFUSE["next"], None
            raise billing.BillingError(message)
        return result(*args) if callable(result) else result
    return call


billing._stripe_create_checkout = _fake(
    "checkout", lambda p: {"url": "https://checkout.stripe.com/c/pay/cs_test_fake"})
billing._stripe_create_portal = _fake(
    "portal", lambda p: {"url": "https://billing.stripe.com/p/session/test_fake"})
billing._stripe_retrieve_subscription = _fake(
    "retrieve", lambda sid: {"id": sid, "items": {"data": [
        {"id": "si_1", "price": {"id": "price_1", "product": "prod_1"}}]}})
billing._stripe_modify_subscription = _fake("modify", lambda sid, p: {"id": sid})


def connect(key="sk_test_fake", whsec=WHSEC):
    os.environ["STRIPE_SECRET_KEY"] = key
    os.environ["STRIPE_WEBHOOK_SECRET"] = whsec


def disconnect():
    os.environ.pop("STRIPE_SECRET_KEY", None)
    os.environ.pop("STRIPE_WEBHOOK_SECRET", None)


def sign(payload, secret=WHSEC, at=None):
    """A Stripe-Signature header, made the way Stripe makes it."""
    at = int(at if at is not None else time.time())
    digest = hmac.new(secret.encode(), f"{at}.{payload}".encode(), hashlib.sha256).hexdigest()
    return f"t={at},v1={digest}"


EVENT_N = [0]


def event(kind, obj, created=None, livemode=False, event_id=None):
    EVENT_N[0] += 1
    return json.dumps({"id": event_id or f"evt_test_{EVENT_N[0]}", "type": kind,
                       "created": created or int(time.time()), "livemode": livemode,
                       "data": {"object": obj}})


def deliver(payload, signature=None):
    return billing.handle_webhook(payload.encode(),
                                  sign(payload) if signature is None else signature)


def days_ahead(n):
    return (date.today() + timedelta(days=n)).isoformat()


def reset_billing(business_id):
    conn = db.get_connection()
    conn.execute("DELETE FROM billing WHERE business_id = ?", (business_id,))
    conn.commit()
    conn.close()


def login(email, password="pw-for-tests-123"):
    client = app.test_client()
    page = client.get("/admin/login").get_data(as_text=True)
    token = re.search(r'name="_csrf_token" value="([^"]+)"', page).group(1)
    client.post("/admin/login", data={"_csrf_token": token, "email": email,
                                      "password": password})
    with client.session_transaction() as s:
        csrf = s.get("csrf_token")
    return client, csrf


BOB = db.get_business_by_slug("bobs_plumbing")
PIZZA = db.get_business_by_slug("crosstown_pizza")
DEMO_ID = db.add_business("Demo copy", "demo-billing-test", BOB["config_path"],
                          is_demo=True, demo_of=BOB["id"])


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------

def test_terms():
    heading("the operator's terms: price and first-bill date")
    terms, errors = billing.parse_terms({"price": "$1", "first_bill_on": "", "note": " pilot "})
    check("$1 is a price (Miller's test charge)", not errors and terms["price_cents"] == 100,
          (terms, errors))
    check("…blank first bill means billed at sign-up", terms["first_bill_on"] is None)
    check("…the note is trimmed", terms["note"] == "pilot")
    terms, errors = billing.parse_terms({"price": "1,250.5"})
    check("1,250.5 is $1,250.50", not errors and terms["price_cents"] == 125050, (terms, errors))
    for raw in ("0.49", "0", "-5", "lots", "20000"):
        _, errors = billing.parse_terms({"price": raw})
        check(f"'{raw}' is refused, in words", errors and raw in errors[0], errors)
    terms, errors = billing.parse_terms({"price": ""})
    check("a blank price is 'not set', not an error", not errors and terms["price_cents"] is None)
    _, errors = billing.parse_terms({"price": "5", "first_bill_on": "next June"})
    check("a date that isn't one is refused", errors and "isn't a date" in errors[0], errors)
    _, errors = billing.parse_terms({"price": "5", "note": "x" * 301})
    check("a note over 300 characters is refused", errors and "note" in errors[0], errors)

    heading("the first-bill date becomes Stripe's free period only when Stripe will take it")
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    ends = billing.free_period_end("2027-06-15", now)
    check("six months out: the free period ends at midday Eastern that day",
          ends == int(datetime(2027, 6, 15, 17, tzinfo=timezone.utc).timestamp()), ends)
    check("tomorrow: too close (Stripe needs 48 hours), so billed at sign-up",
          billing.free_period_end("2026-12-16", now) is None)
    check("a date in the past: billed at sign-up",
          billing.free_period_end("2026-01-01", now) is None)
    check("three days out is far enough",
          billing.free_period_end("2026-12-18", now) is not None)
    said = billing.describe_terms({"price_cents": 4900, "first_bill_on": "2027-06-15"}, now)
    check("said: price and the free period's end",
          said == "$49.00 a month plus any sales tax, free until the first bill on June 15, 2027.", said)
    said = billing.describe_terms({"price_cents": 100, "first_bill_on": "2026-12-16"}, now)
    check("a date too close is said, not silently dropped",
          "billed at sign-up" in said and "too close" in said, said)
    check("no price: said so", billing.describe_terms({}) == "No price set yet.")


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------

def test_checkout():
    heading("checkout asks Stripe for exactly this business's terms")
    reset_billing(BOB["id"])
    db.set_billing_terms(BOB["id"], 100, days_ahead(180), None, "op")
    row = db.get_billing(BOB["id"])
    p = billing.checkout_params(BOB, row, "https://x/ok", "https://x/back", email="owner@bob.test")
    line = p["line_items"][0]
    check("one monthly line at the business's price, in dollars",
          p["mode"] == "subscription" and line["quantity"] == 1
          and line["price_data"]["unit_amount"] == 100
          and line["price_data"]["currency"] == "usd"
          and line["price_data"]["recurring"] == {"interval": "month"}, p)
    check("Answerwick is the seller: Stripe's Managed Payments is off, said outright",
          p.get("managed_payments") == {"enabled": False}, p)
    check("the business's id on the session and on the subscription",
          p["client_reference_id"] == str(BOB["id"])
          and p["metadata"]["business_id"] == str(BOB["id"])
          and p["subscription_data"]["metadata"]["business_id"] == str(BOB["id"]), p)
    check("the free period runs to the first-bill date",
          p["subscription_data"].get("trial_end") == billing.free_period_end(days_ahead(180)), p)
    check("the owner's email goes to Stripe for receipts", p.get("customer_email") == "owner@bob.test")
    check("the price is plus tax, for software", line["price_data"].get("tax_behavior") == "exclusive"
          and line["price_data"]["product_data"].get("tax_code") == "txcd_10103001", line)
    check("no tax is collected until it's switched on", "automatic_tax" not in p
          and "billing_address_collection" not in p, p)
    os.environ["STRIPE_TAX"] = "on"
    try:
        p = billing.checkout_params(BOB, row, "u", "u", email="owner@bob.test")
        check("switched on: Stripe adds it, from an address it asks for",
              p.get("automatic_tax") == {"enabled": True}
              and p.get("billing_address_collection") == "required"
              and "customer_update" not in p, p)
        p = billing.checkout_params(BOB, dict(row, stripe_customer="cus_old"), "u", "u")
        check("…and keeps that address on a customer it knows",
              p.get("customer_update") == {"address": "auto"}, p)
        os.environ["STRIPE_TAX"] = "off"
        check("\"off\" is off", not billing.collects_tax())
    finally:
        os.environ.pop("STRIPE_TAX")
    db.set_billing_terms(BOB["id"], 100, None, None, "op")
    p = billing.checkout_params(BOB, db.get_billing(BOB["id"]), "u", "u")
    check("no first-bill date: no free period", "trial_end" not in p["subscription_data"], p)
    check("…and no email when the operator starts it", "customer_email" not in p, p)
    db.update_billing_from_stripe(BOB["id"], stripe_customer="cus_old", status="canceled")
    p = billing.checkout_params(BOB, db.get_billing(BOB["id"]), "u", "u", email="owner@bob.test")
    check("signing up again reuses the Stripe customer on file",
          p.get("customer") == "cus_old" and "customer_email" not in p, p)

    heading("who can't sign up")
    reset_billing(BOB["id"])
    disconnect()
    db.set_billing_terms(BOB["id"], 100, None, None, "op")
    try:
        billing.start_checkout(BOB, "u", "u")
        check("Stripe not connected: refused", False)
    except billing.BillingError as e:
        check("Stripe not connected: refused, saying which setting", "STRIPE_SECRET_KEY" in str(e))
    connect()
    reset_billing(BOB["id"])
    for name, setup, business in (
            ("no price set", lambda: None, BOB),
            ("already signed up (trialing)", lambda: (
                db.set_billing_terms(BOB["id"], 100, None, None, "op"),
                db.update_billing_from_stripe(BOB["id"], status="trialing")), BOB),
            ("a demo business, even with a price", lambda: db.set_billing_terms(
                DEMO_ID, 100, None, None, "op"), db.get_business_by_id(DEMO_ID))):
        reset_billing(BOB["id"])
        setup()
        before = len(CALLS)
        try:
            billing.start_checkout(business, "u", "u")
            check(f"{name}: refused", False)
        except billing.BillingError:
            check(f"{name}: refused, and Stripe never asked", len(CALLS) == before)
    reset_billing(BOB["id"])
    db.set_billing_terms(BOB["id"], 100, None, None, "op")
    url = billing.start_checkout(BOB, "u", "u")
    check("otherwise: Stripe's checkout address", url.startswith("https://checkout.stripe.com/"), url)


# ---------------------------------------------------------------------------
# The webhook
# ---------------------------------------------------------------------------

def test_webhook():
    heading("the webhook believes only what Stripe signed")
    reset_billing(BOB["id"])
    db.set_billing_terms(BOB["id"], 100, None, None, "op")
    completed = event("checkout.session.completed", {
        "object": "checkout.session", "client_reference_id": str(BOB["id"]),
        "customer": "cus_bob", "subscription": "sub_bob", "metadata": {}})

    os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
    status, _ = deliver(completed)
    check("no webhook secret set: 503 (Stripe retries later), nothing recorded",
          status == 503 and not (db.get_billing(BOB["id"]) or {}).get("stripe_customer"), status)
    connect()
    status, _ = deliver(completed, sign(completed, secret="whsec_someone_else"))
    check("signed with another secret: 400, nothing recorded",
          status == 400 and not db.get_billing(BOB["id"]).get("stripe_customer"), status)
    status, _ = deliver(completed, sign(completed, at=time.time() - 3600))
    check("a genuine signature an hour old (a replay): 400",
          status == 400 and not db.get_billing(BOB["id"]).get("stripe_customer"), status)
    tampered = completed.replace("cus_bob", "cus_evil")
    status, _ = deliver(tampered, sign(completed))
    check("a payload changed after signing: 400", status == 400)
    status, _ = deliver(completed, "")
    check("no signature header at all: 400", status == 400)

    status, _ = deliver(completed)
    row = db.get_billing(BOB["id"])
    check("signed: 200, and the customer and subscription are recorded",
          status == 200 and row["stripe_customer"] == "cus_bob"
          and row["stripe_subscription"] == "sub_bob", (status, row))
    check("…waiting for the first payment until Stripe says more", row["status"] == "incomplete")
    check("…the business's terms untouched", row["price_cents"] == 100)

    heading("subscription and payment events")
    trial_end = int(time.time()) + 180 * 86400
    t0 = int(time.time())
    created = event("customer.subscription.created", {
        "id": "sub_bob", "customer": "cus_bob", "status": "trialing",
        "trial_end": trial_end, "cancel_at_period_end": False,
        "metadata": {"business_id": str(BOB["id"])},
        "items": {"data": [{"current_period_end": trial_end}]}}, created=t0)
    check("subscription created: 200", deliver(created)[0] == 200)
    row = db.get_billing(BOB["id"])
    check("…status trialing, free until the trial end, test mode",
          row["status"] == "trialing" and row["trial_end"].startswith(
              datetime.fromtimestamp(trial_end, timezone.utc).date().isoformat())
          and row["livemode"] == 0, row)
    check("…shown in words", billing.status_words(row) == "Free period")

    stale = event("customer.subscription.updated", {
        "id": "sub_bob", "customer": "cus_bob", "status": "incomplete",
        "metadata": {"business_id": str(BOB["id"])}}, created=t0 - 60)
    deliver(stale)
    check("an older event arriving late doesn't undo a newer one",
          db.get_billing(BOB["id"])["status"] == "trialing")

    zero = event("invoice.paid", {"customer": "cus_bob", "amount_paid": 0})
    deliver(zero)
    check("the $0 invoice that opens a free period isn't recorded as a payment",
          not db.get_billing(BOB["id"]).get("last_payment"))
    paid = event("invoice.paid", {"customer": "cus_bob", "amount_paid": 100})
    deliver(paid)
    row = db.get_billing(BOB["id"])
    check("a $1.00 payment is recorded (found by the Stripe customer)",
          row["last_payment"] == "paid" and row["last_payment_cents"] == 100, row)
    failed = event("invoice.payment_failed", {
        "customer": "cus_unknown", "amount_due": 100,
        "parent": {"subscription_details": {"metadata": {"business_id": str(BOB["id"])}}}})
    deliver(failed)
    row = db.get_billing(BOB["id"])
    check("a failed payment is recorded (found by the subscription's metadata)",
          row["last_payment"] == "failed", row)

    heading("a cancellation scheduled in Stripe's portal")
    ends = int(datetime(2027, 1, 29, 22, 32, tzinfo=timezone.utc).timestamp())

    def sub_update(n, **fields):
        deliver(event("customer.subscription.updated", dict({
            "id": "sub_bob", "customer": "cus_bob", "status": "active",
            "cancel_at_period_end": False, "cancel_at": None,
            "metadata": {"business_id": str(BOB["id"])},
            "items": {"data": [{"current_period_end": ends}]}}, **fields), created=t0 + n))
        return db.get_billing(BOB["id"])

    row = sub_update(1, cancel_at=ends)
    check("given as a date, the old flag false: shown, with the date",
          billing.status_words(row) == "Paying, cancelling on January 29, 2027", row)
    check("…flagged for a look, and no next bill",
          billing.status_tone(row) == "warn" and billing.ends_before_next_bill(row), row)
    row = sub_update(2)
    check("kept after all: back to plain Paying",
          billing.status_words(row) == "Paying" and billing.status_tone(row) == "booked", row)
    row = sub_update(3, cancel_at_period_end=True)
    check("the old flag alone still counts, ending with the period",
          billing.status_words(row) == "Paying, cancelling on January 29, 2027", row)
    row = sub_update(4, cancel_at=ends + 40 * 86400)
    check("ending after the next bill: that bill is still coming",
          billing.cancels_on(row) and not billing.ends_before_next_bill(row), row)

    deleted = event("customer.subscription.deleted", {
        "id": "sub_bob", "customer": "cus_bob", "status": "canceled",
        "metadata": {"business_id": str(BOB["id"])}}, created=t0 + 10)
    deliver(deleted)
    check("cancelled: recorded", db.get_billing(BOB["id"])["status"] == "canceled")

    heading("an event handled once isn't handled again")
    again = event("customer.subscription.updated", {
        "id": "sub_bob", "customer": "cus_bob", "status": "active",
        "metadata": {"business_id": str(BOB["id"])}}, created=t0 + 20, event_id="evt_twice")
    deliver(again)
    db.update_billing_from_stripe(BOB["id"], status="canceled")
    status, text = deliver(again)
    check("the same event id a second time: 200, and nothing changes",
          status == 200 and text == "already handled"
          and db.get_billing(BOB["id"])["status"] == "canceled", (status, text))

    heading("events that aren't for a real business here")
    reset_billing(DEMO_ID)
    deliver(event("checkout.session.completed", {
        "client_reference_id": str(DEMO_ID), "customer": "cus_demo", "subscription": "sub_d"}))
    check("a demo's id: nothing recorded", db.get_billing(DEMO_ID) is None)
    status, _ = deliver(event("customer.subscription.updated", {
        "id": "sub_x", "customer": "cus_nobody", "status": "active",
        "metadata": {"business_id": "999999"}}))
    check("an unknown business: 200 (so Stripe stops sending), nothing recorded",
          status == 200 and db.get_billing(999999) is None)
    status, _ = deliver(event("charge.refunded", {"customer": "cus_bob"}))
    check("an event type we don't use: 200", status == 200)

    heading("through the app's address, which has no form token to check")
    payload = event("invoice.paid", {"customer": "cus_bob", "amount_paid": 4900})
    r = app.test_client().post("/stripe/webhook", data=payload,
                               headers={"Stripe-Signature": sign(payload),
                                        "Content-Type": "application/json"})
    check("POST /stripe/webhook: 200 and recorded",
          r.status_code == 200 and db.get_billing(BOB["id"])["last_payment_cents"] == 4900,
          (r.status_code, r.data[:200]))
    r = app.test_client().post("/stripe/webhook", data=payload,
                               headers={"Stripe-Signature": "t=1,v1=00"})
    check("…a bad signature there: 400", r.status_code == 400, r.status_code)

    heading("Stripe's side of the row is written only through its list of fields")
    try:
        db.update_billing_from_stripe(BOB["id"], price_cents=1)
        check("price_cents is refused", False)
    except ValueError:
        check("price_cents is refused (only the operator sets the price)", True)


# ---------------------------------------------------------------------------
# Changing terms after sign-up
# ---------------------------------------------------------------------------

def test_alerts():
    import threading
    import support
    connect()
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, *a): pass
        def send_message(self, msg): sent.append(msg)

    real_smtp, support.SMTP = support.SMTP, FakeSMTP
    mail_env = {"SMTP_HOST": "smtp.test", "SMTP_USER": "u", "SMTP_PASSWORD": "p",
                "SMTP_FROM": "Answerwick <support@answerwick.test>",
                "SUPPORT_ALERT_EMAIL": "op@billing.test"}
    old_env = {k: os.environ.get(k) for k in mail_env}
    os.environ.update(mail_env)
    client = app.test_client()
    clock = [int(time.time()) + 1000]
    soon = int(datetime(2027, 1, 29, 22, 32, tzinfo=timezone.utc).timestamp())

    def send(kind, obj, livemode=False):
        """Post one event the way Stripe does; the alerts it filed."""
        clock[0] += 1
        seen = {r["id"] for r in db.list_support_requests()}
        payload = event(kind, dict({"customer": "cus_al", "metadata": {
            "business_id": str(BOB["id"])}}, **obj), created=clock[0], livemode=livemode)
        r = client.post("/stripe/webhook", data=payload, headers={"Stripe-Signature": sign(payload)})
        assert r.status_code == 200, r.status_code
        for t in threading.enumerate():
            if t is not threading.current_thread() and t.daemon:
                t.join(timeout=5)
        return [r for r in db.list_support_requests() if r["id"] not in seen]

    def sub(status="active", **fields):
        return dict({"id": "sub_al", "status": status, "cancel_at": None,
                     "items": {"data": [{"current_period_end": soon}]}}, **fields)

    try:
        heading("the operator is told about a failed payment")
        reset_billing(BOB["id"])
        db.set_billing_terms(BOB["id"], 100, None, None, "op")
        check("signing up isn't an alert", send("customer.subscription.created", sub()) == [])
        check("…nor is a payment that went through",
              send("invoice.paid", {"id": "in_1", "amount_paid": 100}) == [])
        new = send("invoice.payment_failed", {"id": "in_2", "amount_due": 100})
        check("a failed payment: one alert, naming the business and the amount",
              len(new) == 1 and BOB["name"] in new[0]["message"]
              and "$1.00 failed" in new[0]["message"], new)
        check("…marked as test money", new[0]["message"].startswith("(Test mode"), new)
        check("…emailed as an alert, not as somebody asking for help",
              len(sent) == 1 and sent[0]["Subject"].startswith("Alert #")
              and "asked for help" not in sent[0].get_content(), [m["Subject"] for m in sent])
        check("…with links to the business's Billing page and the inbox",
              f"/admin/business/{BOB['id']}/billing" in sent[0].get_content()
              and "/admin/support" in sent[0].get_content(), sent[0].get_content())
        check("the same bill failing again on a retry: no second alert",
              send("invoice.payment_failed", {"id": "in_2", "amount_due": 100}) == [])
        check("another bill failing is another alert",
              len(send("invoice.payment_failed", {"id": "in_3", "amount_due": 100})) == 1)

        heading("…and about a customer leaving")
        new = send("customer.subscription.updated", sub(cancel_at=soon, canceled_at=5000))
        check("cancelled: told, with the date it ends",
              len(new) == 1 and "ends on January 29, 2027" in new[0]["message"], new)
        check("Stripe's second event about it: no second alert", send(
            "customer.subscription.updated", sub(cancel_at=soon, canceled_at=5000)) == [])
        new = send("customer.subscription.updated", sub())
        check("kept after all: told", len(new) == 1 and "keep their plan" in new[0]["message"], new)
        check("cancelled a second time: told again", len(send(
            "customer.subscription.updated", sub(cancel_at=soon, canceled_at=6000))) == 1)
        new = send("customer.subscription.deleted", sub("canceled", cancel_at=soon), livemode=True)
        check("the plan ending: told, and with real money it doesn't say test",
              len(new) == 1 and "plan has ended." in new[0]["message"]
              and "Test mode" not in new[0]["message"], new)
        reset_billing(BOB["id"])
        send("customer.subscription.created", sub("past_due", id="sub_b"))
        check("Stripe giving up on a bill: told", "stopped retrying" in "".join(
            r["message"] for r in send("customer.subscription.updated",
                                       sub("unpaid", id="sub_b", latest_invoice="in_9"))))
        new = send("customer.subscription.deleted", sub(
            "canceled", id="sub_b", cancellation_details={"reason": "payment_failed"}))
        check("ended by failed payments: says why",
              len(new) == 1 and "payments kept failing" in new[0]["message"], new)

        heading("a broken alert doesn't bother Stripe")
        real, support.file_request = support.file_request, lambda *a, **k: 1 / 0
        try:
            check("the event is still accepted and recorded",
                  send("invoice.payment_failed", {"id": "in_7", "amount_due": 100}) == []
                  and db.get_billing(BOB["id"])["last_payment"] == "failed")
        finally:
            support.file_request = real
        db.create_user("op2@billing.test", "pw-for-tests-123", is_operator=True)
        op, _ = login("op2@billing.test")
        page = op.get("/admin/support").get_data(as_text=True)
        check("the inbox says it's an automatic alert, from nobody called None",
              "Automatic alert" in page and "<dd>None</dd>" not in page)
    finally:
        support.SMTP = real_smtp
        for k, v in old_env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_changes():
    heading("a new price after sign-up goes to Stripe, from the next bill")
    connect()
    reset_billing(PIZZA["id"])
    CALLS.clear()
    said = billing.save_terms(PIZZA, {"price_cents": 4900, "first_bill_on": None, "note": None}, "op")
    check("not signed up: saved here, Stripe not asked, and said when it applies",
          db.get_billing(PIZZA["id"])["price_cents"] == 4900 and CALLS == []
          and any("when the business signs up" in x for x in said), (CALLS, said))
    billing.save_terms(PIZZA, {"price_cents": 5900, "first_bill_on": None, "note": None}, "op")
    check("…a second change before sign-up doesn't call Stripe either", CALLS == [], CALLS)

    db.update_billing_from_stripe(PIZZA["id"], stripe_customer="cus_p",
                                  stripe_subscription="sub_p", status="active")
    said = billing.save_terms(PIZZA, {"price_cents": 6900, "first_bill_on": None, "note": None}, "op")
    modify = [c for c in CALLS if c[0] == "modify"]
    params = modify[0][1][1] if modify else {}
    item = (params.get("items") or [{}])[0]
    check("signed up: Stripe gets the new price on the same product, no proration",
          modify and modify[0][1][0] == "sub_p" and item.get("id") == "si_1"
          and item["price_data"]["unit_amount"] == 6900
          and item["price_data"]["product"] == "prod_1"
          and item["price_data"].get("tax_behavior") == "exclusive"
          and params.get("proration_behavior") == "none", modify)
    check("…saved here, and said", db.get_billing(PIZZA["id"])["price_cents"] == 6900
          and any("next bill" in s for s in said), said)

    REFUSE["next"] = "Stripe refused that: no such subscription"
    try:
        billing.save_terms(PIZZA, {"price_cents": 7900, "first_bill_on": None, "note": None}, "op")
        check("Stripe refuses: an error", False)
    except billing.BillingError:
        check("Stripe refuses: an error, and the price here is unchanged",
              db.get_billing(PIZZA["id"])["price_cents"] == 6900)
    REFUSE["next"] = None

    heading("a new first-bill date during a free period")
    db.update_billing_from_stripe(PIZZA["id"], status="trialing")
    CALLS.clear()
    try:
        billing.save_terms(PIZZA, {"price_cents": 6900, "first_bill_on": days_ahead(1),
                                   "note": None}, "op")
        check("tomorrow: refused (would charge at once)", False)
    except billing.BillingError:
        check("tomorrow: refused rather than charging at once, Stripe not asked",
              CALLS == [] and db.get_billing(PIZZA["id"])["first_bill_on"] is None)
    billing.save_terms(PIZZA, {"price_cents": 6900, "first_bill_on": days_ahead(60),
                               "note": None}, "op")
    modify = [c for c in CALLS if c[0] == "modify"]
    check("two months out: Stripe's free period moves to it",
          modify and modify[0][1][1].get("trial_end") == billing.free_period_end(days_ahead(60)),
          modify)


# ---------------------------------------------------------------------------
# The pages
# ---------------------------------------------------------------------------

def test_pages():
    heading("the pages: who sees what")
    connect()
    db.create_user("op@billing.test", "pw-for-tests-123", is_operator=True)
    db.create_user("owner@bob.test", "pw-for-tests-123", business_id=BOB["id"])
    db.create_user("visitor@demo.invalid", "pw-for-tests-123", business_id=DEMO_ID)
    op, op_csrf = login("op@billing.test")
    owner, owner_csrf = login("owner@bob.test")
    demo, _ = login("visitor@demo.invalid")

    r = op.get("/admin/billing")
    page = html.unescape(r.get_data(as_text=True))
    check("operator: the Billing page lists the real businesses",
          r.status_code == 200 and BOB["name"] in page and PIZZA["name"] in page, r.status_code)
    check("…not the demos", "Demo copy" not in page)
    check("…and says it's test mode", "Test mode" in page)
    reset_billing(BOB["id"])
    r = op.post(f"/admin/billing/{BOB['id']}/terms",
                data={"_csrf_token": op_csrf, "price": "1", "first_bill_on": "", "note": "pilot"})
    check("operator sets $1, billed at sign-up",
          r.status_code == 302 and db.get_billing(BOB["id"])["price_cents"] == 100, r.status_code)
    r = op.post(f"/admin/billing/{BOB['id']}/terms",
                data={"_csrf_token": op_csrf, "price": "0.10"})
    check("…a price below $0.50 is refused and the old one kept",
          db.get_billing(BOB["id"])["price_cents"] == 100)
    r = op.post(f"/admin/billing/{BOB['id']}/terms", data={"price": "2"})
    check("…without the form token: refused", r.status_code == 400
          and db.get_billing(BOB["id"])["price_cents"] == 100, r.status_code)

    r = owner.get(f"/admin/business/{BOB['id']}/billing")
    page = html.unescape(r.get_data(as_text=True))
    check("owner: their Billing page shows the plan and Set up billing",
          r.status_code == 200 and "$1.00 a month plus any sales tax, billed at sign-up." in page
          and "Set up billing" in page, r.status_code)
    check("…not the operator's terms form or note", "Save terms" not in page and "pilot" not in page)
    check("…the nav links to it", f'/admin/business/{BOB["id"]}/billing"' in r.get_data(as_text=True))
    before = db.get_billing(BOB["id"])
    jan29 = "2027-01-29T22:32:00+00:00"
    db.update_billing_from_stripe(BOB["id"], status="active", period_end=jan29)
    paying = owner.get(f"/admin/business/{BOB['id']}/billing").get_data(as_text=True)
    db.update_billing_from_stripe(BOB["id"], cancel_at=jan29)
    leaving = owner.get(f"/admin/business/{BOB['id']}/billing").get_data(as_text=True)
    check("paying: the next bill's date",
          "Next bill: January 29, 2027" in paying and "cancelling" not in paying)
    check("cancelling: the end date, and no next bill promised",
          "cancelling on January 29, 2027" in leaving and "No more bills" in leaving
          and "Next bill" not in leaving)
    db.update_billing_from_stripe(BOB["id"], status=before["status"],
                                  period_end=before["period_end"], cancel_at=None)
    csp = r.headers.get("Content-Security-Policy", "")
    check("…its forms may end on Stripe's checkout and portal",
          "form-action 'self' https://checkout.stripe.com https://billing.stripe.com" in csp, csp)
    other = owner.get(f"/admin/business/{BOB['id']}/settings").headers.get(
        "Content-Security-Policy", "")
    check("…no other page's may", "form-action 'self';" in other, other)
    r = owner.get(f"/admin/business/{PIZZA['id']}/billing")
    check("owner: another business's Billing page is refused", r.status_code == 403, r.status_code)
    r = owner.post(f"/admin/billing/{BOB['id']}/terms",
                   data={"_csrf_token": owner_csrf, "price": "0.50"})
    check("owner: can't set their own price", r.status_code == 403
          and db.get_billing(BOB["id"])["price_cents"] == 100, r.status_code)

    CALLS.clear()
    r = owner.post(f"/admin/business/{BOB['id']}/billing/checkout",
                   data={"_csrf_token": owner_csrf})
    sent = CALLS[0][1][0] if CALLS else {}
    check("owner: Set up billing sends them to Stripe's checkout (303)",
          r.status_code == 303 and r.headers["Location"].startswith("https://checkout.stripe.com/"),
          (r.status_code, r.headers.get("Location")))
    check("…with their own email, and a way back to this page",
          sent.get("customer_email") == "owner@bob.test"
          and sent.get("success_url", "").endswith(f"/admin/business/{BOB['id']}/billing?from=stripe"),
          sent)
    r = owner.post(f"/admin/business/{BOB['id']}/billing/checkout", data={})
    check("…without the form token: refused", r.status_code == 400, r.status_code)
    r = owner.post(f"/admin/business/{BOB['id']}/billing/manage",
                   data={"_csrf_token": owner_csrf})
    check("Manage billing before signing up: back to the page with a reason",
          r.status_code == 302 and "/billing" in r.headers["Location"], r.status_code)
    db.update_billing_from_stripe(BOB["id"], stripe_customer="cus_bob", status="active")
    r = owner.post(f"/admin/business/{BOB['id']}/billing/manage",
                   data={"_csrf_token": owner_csrf})
    check("Manage billing after: Stripe's customer portal (303)",
          r.status_code == 303 and r.headers["Location"].startswith("https://billing.stripe.com/"),
          r.headers.get("Location"))
    page = html.unescape(owner.get(f"/admin/business/{BOB['id']}/billing").get_data(as_text=True))
    check("signed up: no second Set up billing button", "Set up billing" not in page)

    r = demo.get(f"/admin/business/{DEMO_ID}/billing")
    check("demo: no Billing page", r.status_code == 404, r.status_code)
    page = demo.get(f"/admin/business/{DEMO_ID}/settings").get_data(as_text=True)
    check("…and no Billing link in its nav", "/billing\"" not in page)

    disconnect()
    reset_billing(PIZZA["id"])
    db.set_billing_terms(PIZZA["id"], 4900, None, None, "op")
    page = html.unescape(op.get(f"/admin/business/{PIZZA['id']}/billing").get_data(as_text=True))
    check("Stripe not connected: said, and the button can't be pressed",
          "Stripe isn't connected yet" in page
          and re.search(r"<button[^>]*disabled[^>]*>Set up billing", page), page[:0])


def main():
    test_terms()
    test_checkout()
    test_webhook()
    test_alerts()
    test_changes()
    test_pages()
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    for name in FAILED:
        print(f"  FAILED: {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
