# billing.py — what each business pays, through Stripe. Added 2026-12-15.
#
# The shape (notes/billing.md has the why and the setup steps):
#   - The operator sets each business's terms on the Billing page: a monthly
#     price in dollars (any amount from $0.50, Stripe's smallest charge, so
#     a $1 test is possible) and, optionally, the date of the first bill;
#     before it the service is free. A business can also pay from day one.
#   - "Set up billing" sends the owner to Stripe's own checkout page, which
#     takes the card. We never see card details.
#   - Stripe tells us what happened through a signed webhook: the sign-up,
#     each payment, each failure, a cancellation. Only the webhook writes
#     Stripe's side of the billing row.
#   - "Manage billing" opens Stripe's customer portal: card, invoices,
#     cancelling.
#   - A changed price applies from the next bill (no proration). A failed
#     payment never switches the assistant off by itself: the operator sees
#     it and decides.
#
# Keys come from the environment, never the repository: STRIPE_SECRET_KEY
# (sk_test_... until the company can take real money) and
# STRIPE_WEBHOOK_SECRET (whsec_...). Every Stripe call goes through the
# small _stripe_* functions at the bottom, so tests replace them.

import json
import logging
import os
from datetime import date, datetime, timedelta, timezone

import db

log = logging.getLogger("billing")

CURRENCY = "usd"
TAX_CODE = "txcd_10103001"      # Stripe's code for software as a service, business use
MIN_PRICE_CENTS = 50          # Stripe's smallest charge in US dollars
MAX_PRICE_CENTS = 1_000_000   # $10,000 a month: anything above is a typo
# Stripe refuses a free period that ends less than 48 hours away; a few
# hours' margin so a form saved late in the evening still works.
MIN_FREE_HOURS = 50
# The first bill is taken at this time (UTC) on its date: midday Eastern.
BILL_HOUR_UTC = 17
NOTE_MAX = 300

# Hosts the Billing page's forms end up on (admin/headers.py's form-action).
STRIPE_FORM_HOSTS = ("https://checkout.stripe.com", "https://billing.stripe.com")

# Stripe's subscription statuses, in words for the portal.
STATUS_WORDS = {
    "trialing":           "Free period",
    "active":             "Paying",
    "past_due":           "Payment failed; Stripe is retrying",
    "unpaid":             "Unpaid",
    "canceled":           "Cancelled",
    "incomplete":         "Waiting for the first payment",
    "incomplete_expired": "Sign-up expired",
    "paused":             "Paused",
}
# Statuses where a subscription exists and another sign-up would double-bill.
SUBSCRIBED = {"trialing", "active", "past_due", "unpaid", "incomplete", "paused"}


class BillingError(Exception):
    """Something the person who pressed the button can be told, in words."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def secret_key():
    return os.environ.get("STRIPE_SECRET_KEY", "").strip()


def webhook_secret():
    return os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()


def collects_tax():
    """Whether Stripe works out and adds sales tax: STRIPE_TAX=on.

    Off until the state has given us a Certificate of Authority: New York
    doesn't allow collecting sales tax without one (notes/billing.md)."""
    return os.environ.get("STRIPE_TAX", "").strip().lower() in ("on", "true", "1", "yes")


def mode():
    """'test', 'live', or None when Stripe isn't connected."""
    key = secret_key()
    if not key:
        return None
    return "live" if "_live_" in key else "test"


# ---------------------------------------------------------------------------
# Terms: the operator's price and first-bill date
# ---------------------------------------------------------------------------

def parse_terms(form):
    """(terms, errors) from the Billing form. terms: price_cents (None if
    blank), first_bill_on (ISO date or None), note."""
    errors, terms = [], {}

    raw = (form.get("price") or "").strip().lstrip("$").replace(",", "")
    if not raw:
        terms["price_cents"] = None
    else:
        try:
            cents = round(float(raw) * 100)
        except ValueError:
            cents = None
        if cents is None or not MIN_PRICE_CENTS <= cents <= MAX_PRICE_CENTS:
            errors.append(f"'{raw}' isn't a monthly price between "
                          f"${MIN_PRICE_CENTS / 100:.2f} and ${MAX_PRICE_CENTS / 100:,.0f}.")
        terms["price_cents"] = cents

    raw = (form.get("first_bill_on") or "").strip()
    if not raw:
        terms["first_bill_on"] = None
    else:
        try:
            terms["first_bill_on"] = date.fromisoformat(raw).isoformat()
        except ValueError:
            errors.append(f"'{raw}' isn't a date (YYYY-MM-DD).")
            terms["first_bill_on"] = None

    note = (form.get("note") or "").strip()
    if len(note) > NOTE_MAX:
        errors.append(f"The note is {len(note)} characters; keep it under {NOTE_MAX}.")
    terms["note"] = note or None
    return terms, errors


def money(cents):
    return f"${cents / 100:,.2f}" if cents is not None else "not set"


def free_period_end(first_bill_on, now=None):
    """The moment the first bill is taken, as a Unix time, if it's far enough
    away for Stripe to accept as a free period; None means billed at
    sign-up."""
    if not first_bill_on:
        return None
    now = now or datetime.now(timezone.utc)
    day = date.fromisoformat(first_bill_on)
    moment = datetime(day.year, day.month, day.day, BILL_HOUR_UTC, tzinfo=timezone.utc)
    if moment - now < timedelta(hours=MIN_FREE_HOURS):
        return None
    return int(moment.timestamp())


def describe_terms(row, now=None):
    """The terms in one sentence, as the owner and operator see them."""
    if not row or row.get("price_cents") is None:
        return "No price set yet."
    price = f"{money(row['price_cents'])} a month plus any sales tax"
    first = row.get("first_bill_on")
    if first and free_period_end(first, now):
        return f"{price}, free until the first bill on {long_date(first)}."
    if first:
        return f"{price}, billed at sign-up (the first-bill date, {long_date(first)}, is too close to give a free period)."
    return f"{price}, billed at sign-up."


def status_words(row):
    status = (row or {}).get("status")
    if not status:
        return "Not signed up"
    words = STATUS_WORDS.get(status, status)
    if cancels_on(row):
        words += f", cancelling on {long_date(cancels_on(row))}"
    return words


def cancels_on(row):
    """The date a subscription that still runs is due to end, or None."""
    row = row or {}
    if row.get("status") not in ("active", "trialing", "past_due"):
        return None
    return row.get("cancel_at")


def ends_before_next_bill(row):
    """True when the scheduled cancellation means there is no next bill."""
    ends, bill = cancels_on(row), (row or {}).get("period_end")
    return bool(ends and (not bill or ends <= bill))


def status_tone(row):
    """The chip colour for a status: fine, needs a look, ended, or none."""
    status = (row or {}).get("status")
    if cancels_on(row):
        return "warn"           # a customer leaving is worth a look
    if status in ("trialing", "active"):
        return "booked"
    if status in ("past_due", "unpaid", "incomplete", "paused"):
        return "warn"
    if status in ("canceled", "incomplete_expired"):
        return "refused"
    return "quiet"


def long_date(iso):
    d = date.fromisoformat(iso[:10])
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def save_terms(business, terms, updated_by):
    """Save the operator's terms; if the business already subscribes, carry
    a new price, or a new first-bill date during a free period, to Stripe
    first. Returns sentences saying what happened. Raises BillingError, and
    saves nothing, when Stripe refuses."""
    business_id = business["id"]
    before = db.get_billing(business_id) or {}
    said = []
    subscription = before.get("stripe_subscription")
    live = subscription and before.get("status") in SUBSCRIBED

    price_changed = terms["price_cents"] != before.get("price_cents")
    date_changed = terms["first_bill_on"] != before.get("first_bill_on")

    if live and price_changed:
        if terms["price_cents"] is None:
            raise BillingError("This business is signed up, so it needs a price. "
                               "To stop billing, cancel in Manage billing.")
        _require_connected()
        sub = _stripe_retrieve_subscription(subscription)
        item = sub["items"]["data"][0]
        product = item["price"]["product"]
        product = product["id"] if isinstance(product, dict) else product
        _stripe_modify_subscription(subscription, {
            "items": [{"id": item["id"], "price_data": {
                "currency": CURRENCY, "product": product,
                "unit_amount": terms["price_cents"],
                "tax_behavior": "exclusive",
                "recurring": {"interval": "month"}}}],
            "proration_behavior": "none",
        })
        said.append(f"Stripe will bill {money(terms['price_cents'])} a month from the next bill.")

    if live and date_changed and before.get("status") in ("trialing", "active"):
        ends = free_period_end(terms["first_bill_on"])
        if ends is None:
            raise BillingError("This business is already signed up: a new first-bill date "
                               f"must be at least {MIN_FREE_HOURS // 24 + 1} days away. To "
                               "bill sooner, end the free period in Stripe's dashboard.")
        _require_connected()
        _stripe_modify_subscription(subscription, {"trial_end": ends,
                                                   "proration_behavior": "none"})
        said.append(f"Stripe will take the next bill on {long_date(terms['first_bill_on'])}.")
    elif live and date_changed:
        said.append("The first-bill date only applies to a free period; "
                    "Stripe's billing dates are unchanged.")

    db.set_billing_terms(business_id, terms["price_cents"], terms["first_bill_on"],
                         terms["note"], updated_by)
    if not live and (price_changed or date_changed):
        said.append("These terms apply when the business signs up.")
    return said


# ---------------------------------------------------------------------------
# Checkout and the customer portal
# ---------------------------------------------------------------------------

def _require_connected():
    if not secret_key():
        raise BillingError("Stripe isn't connected yet: STRIPE_SECRET_KEY isn't set.")


def checkout_params(business, row, success_url, cancel_url, email=None, now=None):
    """What we ask Stripe's checkout for: one monthly line at this business's
    price, a free period if the first bill is far enough away, and the
    business's id on both the session and the subscription so the webhook
    can tell whose it is."""
    tag = {"business_id": str(business["id"])}
    params = {
        "mode": "subscription",
        "client_reference_id": str(business["id"]),
        "metadata": tag,
        "line_items": [{
            "quantity": 1,
            "price_data": {
                "currency": CURRENCY,
                "unit_amount": row["price_cents"],
                "recurring": {"interval": "month"},
                # Prices are plus tax (Casey, 2026-12-29). Said even while no
                # tax is collected: Stripe never lets a price change this.
                "tax_behavior": "exclusive",
                "product_data": {"name": f"Answerwick receptionist: {business['name']}",
                                 "tax_code": TAX_CODE},
            },
        }],
        "subscription_data": {"metadata": tag},
        # Answerwick is the seller, not Stripe. New Stripe accounts have
        # Managed Payments (Stripe as merchant of record, 3.5% on top) on by
        # default, and it refused our first live checkout for a missing tax
        # code (2026-12-29). Said here so a dashboard default can't decide it.
        "managed_payments": {"enabled": False},
        "success_url": success_url,
        "cancel_url": cancel_url,
    }
    ends = free_period_end(row.get("first_bill_on"), now)
    if ends:
        params["subscription_data"]["trial_end"] = ends
    if row.get("stripe_customer"):
        params["customer"] = row["stripe_customer"]
    elif email:
        params["customer_email"] = email
    if collects_tax():
        # The tax depends on where the customer is, so the address is asked
        # for, and kept on a customer Stripe already knows.
        params["automatic_tax"] = {"enabled": True}
        params["billing_address_collection"] = "required"
        if "customer" in params:
            params["customer_update"] = {"address": "auto"}
    return params


def start_checkout(business, success_url, cancel_url, email=None):
    """The address of a Stripe checkout page for this business."""
    _require_connected()
    if business.get("is_demo"):
        raise BillingError("Demo businesses don't have billing.")
    row = db.get_billing(business["id"]) or {}
    if row.get("price_cents") is None:
        raise BillingError("There's no price set for this business yet.")
    if row.get("status") in SUBSCRIBED:
        raise BillingError("This business is already signed up. "
                           "Use Manage billing to change the card or cancel.")
    session = _stripe_create_checkout(
        checkout_params(business, row, success_url, cancel_url, email))
    log.info("Checkout started for business %s (%s mode)", business["id"], mode())
    return session["url"]


def portal_url(business, return_url):
    """The address of Stripe's customer portal for this business."""
    _require_connected()
    row = db.get_billing(business["id"]) or {}
    if not row.get("stripe_customer"):
        raise BillingError("This business hasn't signed up yet, so there's nothing to manage.")
    session = _stripe_create_portal({"customer": row["stripe_customer"],
                                     "return_url": return_url})
    return session["url"]


# ---------------------------------------------------------------------------
# The webhook
# ---------------------------------------------------------------------------

def handle_webhook(payload, signature, inbox_url=None):
    """(HTTP status, short text) for one delivery from Stripe.

    400 when the signature doesn't verify: anyone can post to the address,
    and only Stripe knows the secret. A 5xx makes Stripe send it again
    later, which is right for anything that failed on our side.
    """
    secret = webhook_secret()
    if not secret:
        log.warning("A Stripe webhook arrived, but STRIPE_WEBHOOK_SECRET isn't set.")
        return 503, "not configured"
    try:
        _stripe_verify(payload, signature, secret)
    except Exception:
        log.warning("A Stripe webhook failed its signature check.")
        return 400, "bad signature"

    event = json.loads(payload)
    event_id, kind = event.get("id"), event.get("type", "")
    if not event_id:
        return 400, "no event id"
    if db.stripe_event_seen(event_id):
        return 200, "already handled"

    obj = (event.get("data") or {}).get("object") or {}
    handler = HANDLERS.get(kind)
    business_id = None
    before = None
    if handler:
        known = _business_for(obj)
        before = db.get_billing(known) if known is not None else None
        business_id = handler(event, obj)
    db.record_stripe_event(event_id, kind, business_id)
    if business_id is not None:
        _alert_operator(event, obj, business_id, before, inbox_url)
    if handler:
        log.info("Stripe %s for business %s", kind, business_id or "(none matched)")
    return 200, "ok"


def _alert_operator(event, obj, business_id, before, inbox_url=None):
    """Tell the operator (Support inbox, and email when it's set up) about
    news that needs a person: a failed payment, a customer leaving, or one
    who changed their mind. Never raises: a problem with an alert mustn't
    make Stripe send the event again."""
    try:
        news = _news(event, obj, before or {}, db.get_billing(business_id) or {})
        if not news:
            return
        kind, key, words = news
        # Stripe tells one story in several events (a cancellation is two, a
        # failed bill one per retry), so each is claimed once by its key.
        if not db.claim_usage_alert(business_id, str(key), f"billing_{kind}"):
            return
        import support
        business = db.get_business_by_id(business_id)
        message = f"{business['name']}: {words}"
        if not event.get("livemode"):
            message = "(Test mode, no real money.) " + message
        support.file_request(None, business, message, None,
                             f"/admin/business/{business_id}/billing", None, inbox_url)
    except Exception as e:
        log.warning("Couldn't file a billing alert for business %s (%s)",
                    business_id, type(e).__name__)


def _news(event, obj, before, after):
    """(kind, key, sentence) when an event is worth a person's attention."""
    if event.get("type") == "invoice.payment_failed":
        return ("payment_failed", obj.get("id") or event.get("id"),
                f"a payment of {money(obj.get('amount_due') or 0)} failed. Stripe will "
                "retry the card by itself, and their assistant stays on. They can "
                "change the card under Billing, Manage billing.")
    if not str(event.get("type", "")).startswith("customer.subscription."):
        return None
    was, now = before.get("status"), after.get("status")
    if now == "canceled" and was != "canceled":
        why = (" because the payments kept failing"
               if (obj.get("cancellation_details") or {}).get("reason") == "payment_failed"
               else "")
        return ("ended", obj.get("id"),
                f"their plan has ended{why}. No more bills. Their assistant is still "
                "on until you turn it off.")
    if now == "unpaid" and was != "unpaid":
        return ("unpaid", obj.get("latest_invoice") or event.get("id"),
                "Stripe has stopped retrying a failed payment. Their assistant is "
                "still on.")
    leaving, was_leaving = cancels_on(after), cancels_on(before)
    if leaving and leaving != was_leaving:
        return ("cancelling", obj.get("canceled_at") or event.get("id"),
                f"they cancelled their plan. It ends on {long_date(leaving)}; until "
                "then they can still keep it.")
    if was_leaving and not leaving:
        return ("kept", event.get("id"),
                "they had cancelled, and have now decided to keep their plan.")
    return None


def _business_for(obj, customer=None):
    """Whose this is: our id in the metadata or client_reference_id, else the
    Stripe customer already on record. A demo or unknown business is None."""
    candidates = [obj.get("client_reference_id"),
                  (obj.get("metadata") or {}).get("business_id")]
    parent = (obj.get("parent") or {}).get("subscription_details") or {}
    candidates.append((parent.get("metadata") or {}).get("business_id"))
    for raw in candidates:
        try:
            business_id = int(raw)
        except (TypeError, ValueError):
            continue
        business = db.get_business_by_id(business_id)
        if business and not business.get("is_demo"):
            return business_id
    found = db.business_for_stripe_customer(customer or obj.get("customer"))
    return found


def _iso(unix):
    if not unix:
        return None
    return datetime.fromtimestamp(int(unix), timezone.utc).isoformat(timespec="seconds")


def _on_checkout_completed(event, session):
    business_id = _business_for(session)
    if business_id is None:
        return None
    fields = {"livemode": 1 if event.get("livemode") else 0}
    if session.get("customer"):
        fields["stripe_customer"] = session["customer"]
    if session.get("subscription"):
        fields["stripe_subscription"] = session["subscription"]
    row = db.get_billing(business_id) or {}
    if not row.get("status"):
        fields["status"] = "incomplete"
    db.update_billing_from_stripe(business_id, **fields)
    return business_id


def _on_subscription(event, sub):
    business_id = _business_for(sub)
    if business_id is None:
        return None
    row = db.get_billing(business_id) or {}
    created = int(event.get("created") or 0)
    if row.get("stripe_synced_at") and created < row["stripe_synced_at"]:
        return business_id          # an older event, arriving late
    items = (sub.get("items") or {}).get("data") or [{}]
    period_end = items[0].get("current_period_end") or sub.get("current_period_end")
    # A cancellation made in Stripe's portal arrives as a date, cancel_at,
    # with cancel_at_period_end left false (its flexible billing mode; found
    # on the live site 2026-12-29). The older flag, alone, means period end.
    at_period_end = bool(sub.get("cancel_at_period_end"))
    cancel_at = sub.get("cancel_at") or (period_end if at_period_end else None)
    status = "canceled" if event.get("type") == "customer.subscription.deleted" \
        else sub.get("status")
    db.update_billing_from_stripe(
        business_id,
        stripe_customer=sub.get("customer"),
        stripe_subscription=sub.get("id"),
        status=status,
        trial_end=_iso(sub.get("trial_end")),
        period_end=_iso(period_end),
        cancel_at_period_end=1 if at_period_end else 0,
        cancel_at=_iso(cancel_at),
        livemode=1 if event.get("livemode") else 0,
        stripe_synced_at=created)
    return business_id


def _on_invoice(event, invoice):
    paid = event.get("type") == "invoice.paid"
    cents = invoice.get("amount_paid") if paid else invoice.get("amount_due")
    if paid and not cents:
        return None                 # the $0 invoice that opens a free period
    business_id = _business_for(invoice)
    if business_id is None:
        return None
    db.update_billing_from_stripe(
        business_id,
        last_payment="paid" if paid else "failed",
        last_payment_at=_iso(event.get("created")),
        last_payment_cents=cents)
    return business_id


HANDLERS = {
    "checkout.session.completed":     _on_checkout_completed,
    "customer.subscription.created":  _on_subscription,
    "customer.subscription.updated":  _on_subscription,
    "customer.subscription.deleted":  _on_subscription,
    "invoice.paid":                   _on_invoice,
    "invoice.payment_failed":         _on_invoice,
}


# ---------------------------------------------------------------------------
# Stripe itself (replaced in tests)
# ---------------------------------------------------------------------------

def _stripe():
    import stripe
    return stripe


def _stripe_call(do):
    stripe = _stripe()
    try:
        return do(stripe)
    except stripe.StripeError as e:
        # Stripe's message is meant for the developer; it names the field
        # and never the key. Logged, and shown to the operator in short.
        log.warning("Stripe refused: %s", getattr(e, "user_message", None) or e)
        raise BillingError("Stripe refused that: "
                           f"{getattr(e, 'user_message', None) or str(e)[:200]}") from None


def _stripe_create_checkout(params):
    return _stripe_call(lambda s: s.checkout.Session.create(api_key=secret_key(), **params))


def _stripe_create_portal(params):
    return _stripe_call(lambda s: s.billing_portal.Session.create(api_key=secret_key(), **params))


def _stripe_retrieve_subscription(subscription_id):
    return _stripe_call(lambda s: s.Subscription.retrieve(subscription_id, api_key=secret_key()))


def _stripe_modify_subscription(subscription_id, params):
    return _stripe_call(lambda s: s.Subscription.modify(subscription_id, api_key=secret_key(),
                                                        **params))


def _stripe_verify(payload, signature, secret):
    """Raises unless Stripe signed this payload with this secret, within the
    last five minutes (Stripe's library checks both)."""
    _stripe().Webhook.construct_event(payload, signature, secret)
