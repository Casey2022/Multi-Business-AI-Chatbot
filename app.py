# app.py — Flask webhook server and channel adapters.
#
# Architecture:
#   Channel endpoints (/sms, future /webchat/<slug>) are thin adapters.
#   They parse channel-specific input, identify the business, load config,
#   then call process_message() — the channel-agnostic brain.
#   process_message() returns reply text; the endpoint formats it for its
#   channel (TwiML, JSON, etc.) and responds.
#
# Adding a new channel = one new endpoint + one call to process_message().
# The brain never changes.

from dotenv import load_dotenv
load_dotenv()  # Must run before any module reads os.environ

# ---------------------------------------------------------------------------
# Imports
# ---------------------------------------------------------------------------

import logging
import os
import re
from datetime import timedelta

# Logging is configured BEFORE our own modules are imported, and that order
# is load-bearing. rag.py announces its embedding backend at import time, so
# that line is emitted *during* the import statement below. Anything logged
# before handlers exist falls to logging's last-resort handler, which passes
# only WARNING and above — so the line vanished with no error to explain it.
from logging_setup import setup_logging, new_turn, scrub
setup_logging()

from flask import (Flask, request, render_template, redirect, session,
                   url_for, make_response, send_file, abort)
from twilio.twiml.messaging_response import MessagingResponse
from twilio.request_validator import RequestValidator

from config import load_config
from db import (
    init_db,
    save_message,
    get_recent_messages,
    get_business_by_number,
    get_business_by_slug,
)
from rules import get_reply, BOOK_INTENT
from llm import get_llm_reply, start_turn_accounting, turn_cost_summary
from scheduler import handle_booking, is_mid_booking
from conversation import process_message
from phone_utils import normalize as normalize_phone
from admin import admin_bp
import links
import billing

log_boot = logging.getLogger("bootstrap")
log_sec = logging.getLogger("security")
log = logging.getLogger("app")
log_web = logging.getLogger("webchat")
log_cost = logging.getLogger("cost")

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------
def bootstrap():
    """Prepare everything the app needs to serve requests.

    Idempotent by design: safe to run on every boot. Creates tables, clears
    out demo tenants left by the last run, registers any seed business that
    isn't in the database yet, seeds an operator account if no users exist,
    imports a knowledge base for any business without one, and ingests each
    business's documents if their vector collection is missing.

    Every step is 'do this if it isn't already done' rather than 'do this if
    the database looks brand new'. That distinction is the whole point: the
    old version only seeded an EMPTY registry, so three businesses added to
    the seed list never appeared on a machine that already had two, and
    nothing anywhere said so. Setup steps that only work on a fresh install
    aren't setup steps, they're a trap for the second install.
    """
    init_db()

    # Demo tenants don't survive a restart. Their visitor's browser session
    # is gone, their chat history means nothing to anyone, and on an
    # ephemeral filesystem any collection they published was lost with the
    # disk — so a demo that outlived the process is a row that will never be
    # used again and would otherwise sit there until the idle sweep notices.
    try:
        from demo import sweep_all
        # drop_collections=False: this runs in gunicorn's manager process,
        # which must never touch ChromaDB (see vector_boot.py). The orphaned
        # demo collections are dropped by vector_boot instead.
        sweep_all(drop_collections=False)
    except Exception as e:
        # Tidying is not worth failing a boot over.
        log_boot.warning(f"Could not clear old demos: {e}")

    # Register any business in the seed list that isn't here yet. This used
    # to run only when the table was completely EMPTY, which meant adding a
    # new business to the list did nothing on a machine that already had
    # one — the row never appeared, nothing said why, and the only way to
    # find out was to query the database by hand. Seeding is idempotent now,
    # so a restart is all it takes.
    from db import get_all_businesses
    from seed_businesses import seed
    added = seed(quiet=True)
    if added:
        log_boot.info("Registered %d new business(es): %s",
                      len(added), ", ".join(added))
    businesses = get_all_businesses()

    # Seed a default operator if no users exist. The deployed filesystem is
    # ephemeral, so the database is rebuilt on every boot — without this the
    # admin portal would have no accounts and be unreachable.
    from db import get_connection, create_user
    conn = get_connection()
    user_count = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
    conn.close()

    if user_count == 0:
        email    = os.environ.get("ADMIN_EMAIL")
        password = os.environ.get("ADMIN_PASSWORD")
        if email and password:
            # create_user enforces the password policy. A weak ADMIN_PASSWORD
            # must not take the whole app down on boot -- it should fail the
            # same way missing credentials do: loudly, with the portal left
            # unseeded until the environment is corrected.
            try:
                create_user(email, password, business_id=None, is_operator=True)
                log_boot.info(f"Seeded operator account: {email}")
            except ValueError as e:
                log_boot.warning("ADMIN_PASSWORD was rejected (%s) -- the admin "
                                 "portal is unreachable until it is set to a "
                                 "stronger value and the app restarted.", e)
        else:
            log_boot.warning("No users exist and ADMIN_EMAIL / "
                  "ADMIN_PASSWORD are not set — the admin portal is "
                  "unreachable.")

    from import_documents import import_for_business
    for b in businesses:
        if not b["active"]:
            continue
        # A demo clone shares its template's knowledge base until it
        # publishes. sweep_all() above should already have deleted every
        # demo, but that call is wrapped in a try/except that swallows, so
        # skip them here too rather than depend on the sweep having worked.
        # (vector_boot.ingest_all skips them for the same reason.)
        if b["is_demo"]:
            continue
        try:
            config = load_config(b["config_path"], b["id"])

            # A business with no knowledge base yet gets one from its seed
            # Markdown. Registering a business and giving it something to
            # know are two halves of the same job; leaving the second half
            # as a command to remember is how one goes live able to book
            # appointments but unable to answer a single question about
            # itself. No-op once the table has sections — the database is
            # authoritative from then on.
            imported = import_for_business(b, config)
            if imported:
                log_boot.info("Imported %d knowledge section(s) for %s",
                              imported, b["name"])
            # Everything wrong with the config, in words (config_check.py):
            # links to services that don't exist, hours that close before
            # they open, a faq: block nobody reads... The operator's
            # Businesses page shows the same list.
            import config_check
            for found in config_check.problems(b["config_path"], b["id"]):
                log_boot.warning("%s config, %s (%s): %s", b["name"], found["where"],
                                 found["level"], found["says"])
        except Exception as e:
            # A broken config shouldn't stop the server from starting —
            # that business just won't be fully set up until it's fixed.
            log_boot.warning(f"Setup failed for {b['name']}: {e}")

    # The vector collections are built in a separate process, never here.
    # With gunicorn --preload (Render's default) this function runs in the
    # manager process, and a ChromaDB client created here is copied into
    # every worker, where the first search freezes. See vector_boot.py.
    from vector_boot import run_in_subprocess
    run_in_subprocess()

    log_boot.info(f"Ready — {len(businesses)} business(es) registered.")
    
app = Flask(__name__)

# ---------------------------------------------------------------------------
# Session security
# ---------------------------------------------------------------------------
#
# The secret key signs the session cookie, and the session cookie is the only
# thing separating a stranger from the admin portal. This used to fall back
# to the literal string "dev-secret-change-in-production" — which lives in a
# public GitHub repository. Anyone who noticed could have signed a cookie
# claiming to be the operator and had write access to every business, and
# nothing would have looked wrong from the outside.
#
# So it fails closed. A missing secret is a configuration error, and a
# configuration error should stop the program rather than let it serve
# requests it can't actually secure. A deployment that refuses to boot is a
# problem you find in a minute; a deployment signing cookies with a public
# string is one you find when someone tells you.
SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY is not set. It signs the session cookie, so without it "
        "anyone could forge a login. Generate one with:\n"
        "    python3 -c 'import secrets; print(secrets.token_hex(32))'\n"
        "and set it in .env locally, or in the environment on the host."
    )
app.secret_key = SECRET_KEY

app.config.update(
    # Never send the session cookie over plain HTTP. Off by default in
    # Flask; the deployed site is HTTPS-only, and on a local HTTP dev server
    # this would stop logins working, hence the env switch.
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true").lower() == "true",
    # Not readable from JavaScript. Already Flask's default — set explicitly
    # so a future config change can't quietly turn it off.
    SESSION_COOKIE_HTTPONLY=True,
    # Not sent on cross-site POSTs. This is real CSRF defence in modern
    # browsers, and it does not replace a token — an older browser, or a
    # same-site subdomain, gets none of it.
    SESSION_COOKIE_SAMESITE="Lax",
    # A signed-in session goes stale after a day of inactivity. Sessions
    # were browser-session cookies with no expiry at all, so an owner who
    # signed in on a shared machine stayed signed in until it rebooted.
    PERMANENT_SESSION_LIFETIME=timedelta(
        hours=int(os.environ.get("SESSION_HOURS", "24"))),
    # The biggest thing anyone sends is an owner's photo (5MB, shrunk in the
    # browser first). Without a cap, Flask reads a request of any size.
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,
)

# Secure-by-default is right for the deployed site and a trap for local
# development: over plain http://127.0.0.1 the browser silently refuses to
# store the cookie, so logging in appears to work and then doesn't stick,
# with nothing on screen or in the log explaining it. Say so at boot.
if app.config["SESSION_COOKIE_SECURE"]:
    log_boot.info("Session cookies are HTTPS-only. Testing over plain "
                  "http://127.0.0.1? Set COOKIE_SECURE=false in .env or "
                  "logins won't stick.")

init_db()          # tables only — no ChromaDB access before fork
app.register_blueprint(admin_bp)

# Which business each request spends for: budget.py caps demos per day and
# every business per month, and needs to know before the view runs.
import budget
app.before_request(budget.scope_request)
app.teardown_request(budget.end_request)

# Run the startup sequence.
#
# This call has to be here, at module scope. gunicorn imports `app:app` and
# then serves; it never calls anything else, and neither does the dev
# server. So bootstrap() — which registers businesses, imports their
# knowledge bases and ingests their vector collections — was defined,
# documented, maintained, and never once executed. Everything it promises
# to do automatically was in fact being done by hand, and the only symptom
# was a business whose bot knew nothing about it.
#
# Safe with or without gunicorn --preload, and Render turns --preload ON
# (its GUNICORN_CMD_ARGS default, invisible in the dashboard). This module
# may be imported in the manager process and copied into workers, so
# nothing here may create a ChromaDB client: bootstrap() builds the
# collections in a separate process (vector_boot.py), and workers open
# their own client on their first search. Until 2026-09-26 this comment
# said the Procfile didn't use --preload, which was true and irrelevant:
# Render doesn't read the Procfile's flags, and adds its own.
#
# Wrapped because a business with a bad config should cost that business
# its RAG, not cost everyone the server.
try:
    bootstrap()
except Exception as e:
    log_boot.exception("Bootstrap failed — serving anyway: %s", e)

# What startup cost, in memory. Render's free plan has no metrics page, so
# the log is the only place to see how close the worker starts to its limit.
try:
    import resources
    log_boot.info("After startup: %s", resources.summary())
except Exception:
    pass

# The one thing startup must not leave behind. If a ChromaDB client exists
# now, something in bootstrap() opened one in what may be gunicorn's
# manager process, and every worker's first search will freeze.
try:
    import rag as _rag
    if _rag._chroma_client is not None:
        log_boot.error("Startup opened a ChromaDB client in process %s. Under "
                       "gunicorn --preload every worker will inherit it and "
                       "hang on its first search. Move that call into "
                       "vector_boot.py.", _rag._chroma_pid)
except Exception:
    pass

# ---------------------------------------------------------------------------
# Security — Twilio webhook signature verification
# ---------------------------------------------------------------------------

_twilio_validator = RequestValidator(os.environ.get("TWILIO_AUTH_TOKEN", ""))

# Dev bypass: set ALLOW_UNSIGNED_REQUESTS=true in .env to accept curl tests.
# Default is False — unsigned requests are rejected unless explicitly allowed.
# In production: leave unset or set to false.
ALLOW_UNSIGNED_REQUESTS = (
    os.environ.get("ALLOW_UNSIGNED_REQUESTS", "false").lower() == "true"
)


def is_valid_twilio_request():
    """Return True if the current request carries a valid Twilio signature.

    Returns True unconditionally when ALLOW_UNSIGNED_REQUESTS is set,
    but logs a loud warning so the bypass is never silently left on
    in production.
    """
    if ALLOW_UNSIGNED_REQUESTS:
        signature = request.headers.get("X-Twilio-Signature", "")
        if not signature:
            log_sec.warning("ALLOW_UNSIGNED_REQUESTS=true "
                  "— accepting unsigned request")
        return True

    signature = request.headers.get("X-Twilio-Signature", "")
    if not signature:
        log_sec.warning("Rejected: no X-Twilio-Signature header")
        return False

    is_valid = _twilio_validator.validate(
        request.url,
        request.form.to_dict(),
        signature
    )
    if not is_valid:
        log_sec.warning(f"Rejected: signature mismatch for {request.url}")
    return is_valid


# ---------------------------------------------------------------------------
# Channel-agnostic brain
# ---------------------------------------------------------------------------

def safe_process_message(message, sender_id, business_id, config, channel):
    """process_message, but a bug becomes an apology instead of a crash.

    Without this, any exception reached Flask as an HTML error page. The
    chat widget can't read that, so it showed "couldn't reach the assistant"
    (2026-09-25), and Twilio would have sent the customer nothing at all.
    The traceback still goes to the log in full.
    """
    try:
        return process_message(message, sender_id, business_id, config,
                               channel=channel)
    except Exception as e:
        import budget
        import usage
        if isinstance(e, (budget.Spent, usage.OutOfCredit)):
            # Refused for money somewhere process_message didn't expect:
            # still the phone number, not "try again in a minute".
            log.warning("A turn for business %s was refused for money (%s)",
                        business_id, type(e).__name__)
            return budget.over_budget_reply(config)
        log.exception("Unhandled error answering %s on %s (business %s)",
                      sender_id, channel, business_id)
        from llm import unavailable_reply
        return unavailable_reply(config)


def _customer_config(business):
    """load_config for a route a customer reaches, or None when the config
    can't be loaded at all. Before (measured 2026-10-23), a config that
    wouldn't load gave the chat page a bare "Internal Server Error", every
    message a 500 the chat called "couldn't reach the assistant, try
    again", and a real text no reply at all. The reason is on the
    operator's Businesses page (config_check.py); here it's one log line."""
    try:
        return load_config(business["config_path"], business["id"])
    except Exception as e:
        log.warning("%s config won't load (%s: %s); customers are asked to call. "
                    "The Businesses page says what's wrong.", business["name"],
                    type(e).__name__, e)
        return None


def _offline_reply(business):
    """llm.offline_reply with the business's phone, read without the config
    that won't load (config.phone_without_loading)."""
    from config import phone_without_loading
    from llm import offline_reply
    return offline_reply(phone_without_loading(business))


# ---------------------------------------------------------------------------
# Channel adapters
# ---------------------------------------------------------------------------

def _client_ip():
    """The caller's address (ratelimit.client_address: counted from the
    right of X-Forwarded-For, past the proxies; the first entry is whatever
    the visitor sends)."""
    import ratelimit
    return ratelimit.client_address(request.headers.get("X-Forwarded-For", ""),
                                    request.remote_addr)


@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    """Stripe's news about a business's billing: a sign-up, a payment, a
    failure, a cancellation (billing.handle_webhook). Exempt from the CSRF
    token (Stripe can't have one); Stripe's signature is checked instead."""
    status, text = billing.handle_webhook(request.get_data(),
                                          request.headers.get("Stripe-Signature"),
                                          inbox_url=links.public_url("admin.support_inbox"))
    return text, status, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/sms", methods=["POST"])
def sms_reply():
    """Twilio SMS channel adapter.

    Receives Twilio's webhook, identifies the business from the 'To' number,
    loads the right config, calls process_message(), returns TwiML.
    """
    # Security gate — must pass before touching any message content.
    if not is_valid_twilio_request():
        return "Forbidden", 403

    # Parse Twilio's form-encoded webhook body.
    incoming_msg = request.form.get("Body", "").strip()
    from_number  = normalize_phone(request.form.get("From", "unknown"))
    to_number    = normalize_phone(request.form.get("To",   "unknown"))

    # Identify which business this webhook is for. Before anything logs its
    # name: this used to log business["name"] first, a NameError on every
    # real text that nothing caught because no real text had arrived yet
    # (found 2026-10-12 while building the simulator on this same path).
    business = get_business_by_number(to_number)
    if not business:
        log.warning(f"No business registered for {to_number}")
        return "Forbidden", 404

    reply_text = sms_turn(business, from_number, incoming_msg)

    # Format the reply as TwiML XML for Twilio.
    resp = MessagingResponse()
    resp.message(reply_text)
    return str(resp)


def sms_turn(business, from_number, incoming_msg):
    """One text in, one text out: the SMS channel, shared by the Twilio
    webhook and the simulator on the demo page (/textsim), so what the
    simulator shows is what a phone would get."""
    import sms
    new_turn()      # every line logged for this message shares one id
    log.info("Incoming SMS for %s from %s (%s)", business["name"],
             from_number, scrub(incoming_msg))
    log.debug("SMS content from %s: %r", from_number, incoming_msg)
    config = _customer_config(business)
    if config is None:
        return sms.for_sms(_offline_reply(business))
    log.info(f"Serving: {business['name']} (id={business['id']})")
    # The channel-agnostic brain, with the SMS channel's instructions.
    reply_text = safe_process_message(
        incoming_msg, from_number, business["id"], config, channel="sms")
    # Curly quotes and dashes would turn the whole text into Unicode and
    # double its segments; a phone shows the plain ones just as well.
    return sms.for_sms(reply_text)

@app.route("/webchat/<slug>", methods=["POST"])
def webchat_reply(slug):
    """Web chat channel adapter.

    Accepts JSON: {"message": str, "session_id": str}
    Returns JSON:  {"reply": str}

    The session_id plays the role the phone number plays for SMS — it's
    the key for history, booking state, and appointments. Generated
    client-side and kept in the browser for 7 days, so a reload carries on
    the same conversation (webchat_history re-shows it).
    """
    business = get_business_by_slug(slug)
    if not business:
        return {"error": "Unknown business"}, 404

    data = request.get_json(silent=True) or {}
    message    = (data.get("message") or "").strip()
    session_id = (data.get("session_id") or "").strip()

    if not message or not session_id:
        return {"error": "message and session_id are required"}, 400

    # Cap message length — a web form can send arbitrarily large payloads,
    # unlike SMS which is naturally capped by the carrier.
    if len(message) > 1000:
        return {"error": "Message too long"}, 400

    # Every message here costs an LLM call and an embedding call. This
    # endpoint is public, so the limit is the difference between a demo and
    # a bill. Counted per session AND per IP: a script that mints a fresh
    # session_id per request would sail past a session-only limit.
    import ratelimit
    allowed, wait = ratelimit.webchat(slug, session_id, _client_ip())
    if not allowed:
        log_web.warning("Rate limited %s (%s) on %s", session_id,
                        _client_ip(), slug)
        return {"reply": "You're sending messages faster than I can keep up "
                         "with. Give me a moment and try again.",
                "retry_after": wait}, 429
    note = budget.refusal()
    if note:
        return {"reply": note}

    config      = _customer_config(business)
    if config is None:
        return {"reply": _offline_reply(business)}
    business_id = business["id"]

    # A demo is swept once nobody has used it for a while, and this is what
    # "used" means for a visitor who is chatting rather than clicking around
    # the portal. Cheap enough to run on every message; skipped entirely for
    # real businesses, which are never swept.
    if business.get("is_demo"):
        from demo import touch
        touch(business_id)

    new_turn()
    log_web.info("%s <- %s (%s)", business["name"], session_id, scrub(message))
    log_web.debug("Web chat content from %s: %r", session_id, message)

    reply_text = safe_process_message(
        message, session_id, business_id, config, channel="webchat"
    )

    return {"reply": reply_text}

def _delivery_time(business):
    """Now, in the business's time zone, for stamping a notice delivered; or
    None when the config can't say (it won't load, or its time zone isn't
    one). The chat pages poll every few seconds: before, each poll was a
    500 (measured 2026-10-23). None means no news this time; nothing is
    marked delivered, so nothing is lost."""
    import clock
    config = _customer_config(business)
    if config is None:
        return None
    try:
        return clock.business_now(config).isoformat(timespec="seconds")
    except Exception as e:
        log.warning("%s: can't tell the time there (%s: %s)", business["name"],
                    type(e).__name__, e)
        return None


@app.route("/webchat/<slug>/updates", methods=["GET"])
def webchat_updates(slug):
    """Messages the business sent this chat without being asked.

    The chat page calls this every few seconds. Today that means notices
    from notify.py: the owner moved or cancelled this customer's appointment.
    Collected notices are marked delivered and added to the conversation, so
    each one is shown once. Returns {"messages": [text, ...]}.

    No model or embedding call, so it isn't counted against the chat rate
    limit: one indexed read, plus at most one Google Calendar sync a minute
    per business. The session id is the only key, as it is for /webchat.
    """
    business = get_business_by_slug(slug)
    if not business:
        return {"error": "Unknown business"}, 404
    session_id = (request.args.get("session_id") or "").strip()
    if not re.fullmatch(r"web_[a-z0-9]{1,32}", session_id):
        return {"error": "session_id is required"}, 400

    # A move or cancellation the owner made in Google Calendar only becomes
    # a notice once reconcile has seen it. The owner may never open the
    # portal, so the customer's open chat pulls changes too, at most once a
    # minute per business (one cheap sync-token call to Google).
    from reconcile import maybe_reconcile
    maybe_reconcile(business, min_interval=60)

    from db import collect_notifications
    delivered_at = _delivery_time(business)
    if delivered_at is None:
        return {"messages": []}
    notes = collect_notifications(business["id"], session_id, delivered_at)
    if notes:
        log_web.info("Delivered %d notice(s) to %s", len(notes), session_id)
    return {"messages": [n["body"] for n in notes]}


# Session ids the page keeps across reloads (2026-10-17): "web_" and 24
# characters from crypto.getRandomValues, about 120 bits. Holding one means
# reading that chat back, so only these long ones can: the older 8-character
# ids came from Math.random and weren't kept, and are too short to be a key.
_KEPT_SESSION = re.compile(r"web_[a-z0-9]{24,32}")
HISTORY_MESSAGES = 40


@app.route("/webchat/<slug>/history", methods=["GET"])
def webchat_history(slug):
    """The chat so far, for a page that was reloaded: the customer's
    messages, the replies and any notices, oldest first. Returns
    {"messages": [{"from": "customer"|"bot", "text", "notice"}]}.

    No model call; rate limited per address so session ids can't be tried
    by the thousand. Notices still waiting are left for /updates, which the
    page calls straight after."""
    business = get_business_by_slug(slug)
    if not business:
        return {"error": "Unknown business"}, 404
    session_id = (request.args.get("session_id") or "").strip()
    if not _KEPT_SESSION.fullmatch(session_id):
        return {"error": "session_id is required"}, 400
    import ratelimit
    allowed, wait = ratelimit.webchat_history(_client_ip())
    if not allowed:
        return {"error": "Too many requests", "retry_after": wait}, 429
    from db import chat_transcript
    turns = chat_transcript(session_id, business["id"], limit=HISTORY_MESSAGES)
    return {"messages": [{"from": "customer" if t["role"] == "user" else "bot",
                          "text": t["content"], "notice": t["notice"]} for t in turns]}


# ---------------------------------------------------------------------------
# The text-message simulator: the SMS channel without Twilio
# ---------------------------------------------------------------------------

_SIM_NUMBER = re.compile(r"\+1555\d{7}")


# The simulator's number is the server's, signed. The page used to invent it
# with Math.random (10 million numbers) and send it with every text, and the
# server took whatever came: anyone could pick another visitor's number, read
# its notices from /updates or text as them (tenancy sweep, 2026-10-20). Now
# the page gets a number with a signature made with SECRET_KEY, sends both
# back, and a number the server didn't sign is refused. One per page load, as
# before: a reload starts a fresh conversation (the page keeps no history).
def _sim_signer():
    from itsdangerous import URLSafeSerializer
    return URLSafeSerializer(app.secret_key, salt="textsim-number")


def _new_sim_number(business_id):
    """An invented +1555 number nobody has used at this business yet."""
    import secrets
    from db import get_recent_messages
    for _ in range(20):
        phone = f"+1555{secrets.randbelow(10**7):07d}"
        if not get_recent_messages(phone, business_id, limit=1):
            return phone
    return phone


def _sim_number_from(token):
    """The number a signed token carries, or None if we didn't sign it."""
    from itsdangerous import BadSignature
    try:
        phone = _sim_signer().loads(token or "")
    except BadSignature:
        return None
    return phone if isinstance(phone, str) and _SIM_NUMBER.fullmatch(phone) else None


@app.route("/chat/<slug>/text", methods=["GET"])
def text_page(slug):
    """The same assistant, as a text conversation on a phone.

    Runs the real SMS path (sms_turn: the SMS channel's instructions, plain
    punctuation, segments) with an invented 555 number standing in for the
    customer's phone. Nothing is sent anywhere; real texting is a Twilio
    number away (see notes/future_directions.md and the status doc)."""
    business = get_business_by_slug(slug)
    if not business:
        return "Unknown business", 404
    import sms
    config = _customer_config(business)
    phone = _new_sim_number(business["id"])
    return _unindexed(render_template(
        "text.html", business=business, is_demo=bool(business.get("is_demo")),
        sim_phone=phone, sim_token=_sim_signer().dumps(phone),
        cost_out=sms.COST_OUT_CENTS, cost_in=sms.COST_IN_CENTS,
        greeting=(f"Hi! This is {config['business']['name']}. Text us a question "
                  f"or to book." if config else _offline_reply(business))), business)


@app.route("/textsim/<slug>", methods=["POST"])
def textsim_reply(slug):
    """JSON {"message", "token"} -> {"reply", "out": segments, "in": segments}.

    `token` is the simulator's invented number (+1555 and seven digits),
    signed by text_page; the number itself is never taken from the page.
    Limited exactly like /webchat: every message is a model call."""
    import ratelimit
    import sms
    business = get_business_by_slug(slug)
    if not business:
        return {"error": "Unknown business"}, 404
    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    phone = _sim_number_from(data.get("token"))
    if not message or not phone:
        return {"error": "message and a simulated phone number are required"}, 400
    if len(message) > 1000:
        return {"error": "Message too long"}, 400
    allowed, wait = ratelimit.webchat(slug, phone, _client_ip())
    if not allowed:
        return {"reply": "You're texting faster than I can keep up with. Give me "
                         "a moment and try again.", "retry_after": wait}, 429
    note = budget.refusal()
    if note:
        return {"reply": note, "out": sms.segments(note), "in": sms.segments(message)}
    reply = sms_turn(business, phone, message)
    return {"reply": reply, "out": sms.segments(reply), "in": sms.segments(message)}


@app.route("/textsim/<slug>/updates", methods=["GET"])
def textsim_updates(slug):
    """Texts the business sent this simulated phone unasked (a moved or
    cancelled appointment): the web chat's pickup, keyed by the number, which
    comes from the signed token (?token=), so only that page can read them."""
    import sms
    from db import collect_notifications
    business = get_business_by_slug(slug)
    if not business:
        return {"error": "Unknown business"}, 404
    phone = _sim_number_from(request.args.get("token"))
    if not phone:
        return {"error": "phone is required"}, 400
    from reconcile import maybe_reconcile
    maybe_reconcile(business, min_interval=60)
    delivered_at = _delivery_time(business)
    if delivered_at is None:
        return {"messages": []}
    notes = collect_notifications(business["id"], phone, delivered_at)
    return {"messages": [{"text": sms.for_sms(n["body"]),
                          "out": sms.segments(sms.for_sms(n["body"]))} for n in notes]}


def prospect_of(business):
    """The "unofficial demo" details for a prospect demo or a copy of one
    (demo.prospect_of), for the banner in the chat, text and portal pages."""
    from demo import prospect_of as find
    return find(business)


app.add_template_global(prospect_of, "prospect_of")


def customer_chat_url(business):
    """Where to see the chat as a customer would: over pictures of their own
    website for a prospect demo that has them (the same copy, so a change
    just published shows), the chat page for everyone else."""
    from demo import site_pictures
    prospect = prospect_of(business)
    if prospect and site_pictures(prospect["slug"]):
        return url_for("demo_site", slug=business["slug"])
    return url_for("chat_page", slug=business["slug"])


app.add_template_global(customer_chat_url, "customer_chat_url")

# Prospect demos are shared by link with one business, so search engines are
# asked to leave them out: this header on every page of one, and a meta tag
# in the page as well (some crawlers read only one of the two).
NOINDEX = "noindex, nofollow"


def _unindexed(page, business):
    response = make_response(page)
    if prospect_of(business):
        response.headers["X-Robots-Tag"] = NOINDEX
    return response


@app.route("/demo", methods=["GET"])
def demo_picker():
    """Pick a business to explore. The front door of the sandbox."""
    from demo import catalogue
    return render_template("demo_picker.html", templates=catalogue(),
                           error=request.args.get("error"))


@app.route("/demo/b/<slug>", methods=["GET"])
def demo_prospect(slug):
    """One business's demo, by link: the page sent to a prospect.

    Not on the picker (demo.TEMPLATES `listed: False`). A listed or unknown
    slug is a 404 the same as a business that doesn't exist, so the address
    can't be used to find out which businesses are set up here. Starting it
    is the same POST /demo/start as the picker, with the same rate limit,
    ceiling and daily budget."""
    from demo import unlisted
    entry = unlisted(slug)
    if not entry:
        return "Not found", 404
    response = make_response(render_template(
        "demo_picker.html", templates=[entry], prospect=entry,
        error=request.args.get("error")))
    response.headers["X-Robots-Tag"] = NOINDEX
    return response


def _demo_error(slug, message):
    """Back to where the visitor started: the link page for a prospect demo
    (the picker doesn't show it), the picker otherwise."""
    from demo import unlisted
    if unlisted(slug):
        return redirect(url_for("demo_prospect", slug=slug, error=message))
    return redirect(url_for("demo_picker", error=message))


@app.route("/demo/start", methods=["POST"])
def demo_start():
    """Mint a demo tenant for this visitor and sign them in as its owner.

    The visitor gets a whole business of their own — settings, knowledge
    base, diary — cloned from the template they picked. Nothing they do
    here can reach the business it was cloned from.
    """
    slug = (request.form.get("template") or "").strip()

    # This endpoint writes rows, so it's limited harder than chat is. The
    # other two halves of the same defence live in demo.py: a ceiling on
    # how many demos exist at once, and a sweep that clears the idle ones.
    import ratelimit
    allowed, wait = ratelimit.demo_start(_client_ip())
    if not allowed:
        log_web.warning("Demo creation throttled for %s", _client_ip())
        return _demo_error(
            slug, f"That's a lot of demos. Try again in {max(wait, 1)} seconds.")

    from demo import clone_template
    minted = clone_template(slug)
    if not minted:
        return _demo_error(slug, "Couldn't start that demo just now — please try another.")

    # Sign them in as the clone's owner. Set directly rather than posting
    # the generated password back through the login form: the password
    # exists because the users table requires one, and putting it on the
    # wire would only give it somewhere to leak.
    #
    # If somebody was already signed in, remember who. Starting a demo used
    # to replace their session with no warning and no way back: an operator
    # who clicked a demo out of curiosity found their own dashboard
    # redirecting them into a sandbox business, with nothing on screen
    # saying why. The nav offers them a way back now.
    #
    # Only a session that is really signed in is set aside (current_user,
    # which checks the password hasn't changed since), with the version it
    # signed in under, so the way back checks it again. And the demo's own
    # account gets its own version: carrying the operator's over ended the
    # demo at once for anyone who had ever changed their password
    # (measured 2026-10-24).
    from admin.auth import current_user
    from db import get_user_by_email
    signed_in = current_user()
    session.pop("displaced_user", None)
    session.pop("displaced_version", None)
    if signed_in and signed_in["email"] != minted["email"]:
        session["displaced_user"] = signed_in["email"]
        session["displaced_version"] = signed_in.get("session_version") or 0
        log_web.info("Demo replaced the session of %s", signed_in["email"])
    session["user_email"] = minted["email"]
    session["session_version"] = (get_user_by_email(minted["email"]) or {}).get(
        "session_version") or 0
    # permanent=True is what arms PERMANENT_SESSION_LIFETIME. It reads
    # backwards: permanent=False means a browser-session cookie, which
    # sounds safer but has no timeout at all — it lives as long as the
    # browser does, and every modern browser restores sessions after a
    # restart. permanent=True plus a lifetime is an idle timeout, refreshed
    # on each request, which is what we actually want.
    session.permanent = True
    log_web.info("Demo started: %s from template %r",
                 minted["business"]["slug"], slug)
    # A prospect whose website was pictured (site_shots.py) sees our chat
    # on their own site first; everyone else lands in the chat page.
    return redirect(customer_chat_url(minted["business"]))


@app.route("/chat/<slug>", methods=["GET"])
def chat_page(slug):
    """Serve the customer-facing chat page for a business.

    This lives at /chat, not /demo, because "demo" had quietly come to mean
    two different things: a demo OF the chatbot (this page, for any
    business, including real clients) and a demo TENANT (a throwaway clone
    with is_demo = 1). /demo/bobs_plumbing was the real Bob's Plumbing while
    /demo/demo-bobs_plumbing-0fe37a was a clone, and nothing in the URL said
    which. One word doing two jobs is how the wrong business gets opened.

    Now /chat/<slug> is the chat page for anyone, and "demo" means only the
    sandbox: /demo picks a business, /demo/start mints a clone.
    """
    business = get_business_by_slug(slug)
    if not business:
        return "Unknown business", 404
    config = _customer_config(business)
    return _unindexed(render_template(
        "demo.html",
        business=business,
        is_demo=bool(business.get("is_demo")),
        greeting=(f"Hi! I'm the {config['business']['name']} assistant. How can I help?"
                  if config else _offline_reply(business)),
    ), business)
@app.route("/chat/<slug>/embed", methods=["GET"])
def chat_embed(slug):
    """The chat page without its frame (no top bar, no notes), for the panel
    the widget opens (static/widget.js). It may be shown in a frame on our
    own pages only (admin/headers.allow_own_frame); a client's own website
    would be named there when the widget goes onto real sites."""
    business = get_business_by_slug(slug)
    if not business:
        return "Unknown business", 404
    from admin.headers import allow_own_frame
    allow_own_frame()
    config = _customer_config(business)
    return _unindexed(render_template(
        "demo.html", business=business, embed=True,
        is_demo=bool(business.get("is_demo")),
        greeting=(f"Hi! I'm the {config['business']['name']} assistant. How can I help?"
                  if config else _offline_reply(business)),
    ), business)


@app.route("/site/<slug>.js", methods=["GET"])
def site_chat_script(slug):
    """The script a client's website loads (site_chat.py). Switched off, a
    demo or a slug nobody has: a script that does nothing, so their page
    never shows an error of ours. Kept by browsers for five minutes, which
    is how long the off switch can take."""
    import site_chat
    business = get_business_by_slug(slug)
    config = _customer_config(business) if business else None
    found = site_chat.active(business, config)
    text = site_chat.OFF
    if found:
        text = site_chat.script(config["business"]["name"], found,
                                links.public_url("site_chat_frame", slug=slug),
                                request.host.split(":")[0].lower())
    response = make_response(text)
    response.mimetype = "text/javascript"
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


@app.route("/site/<slug>/chat", methods=["GET"])
def site_chat_frame(slug):
    """The chat inside the button's panel on a client's website. Only the
    websites they listed may frame it (admin/headers.allow_frames_from)."""
    import site_chat
    from admin.headers import allow_frames_from
    business = get_business_by_slug(slug)
    config = _customer_config(business) if business else None
    found = site_chat.active(business, config)
    if not found:
        return "Not found", 404
    allow_frames_from(site_chat.framed_by(found["hosts"], local=links.is_local(request.host)))
    response = make_response(render_template(
        "demo.html", business=business, embed=True, site=True, is_demo=False,
        phone=config["business"].get("phone"),
        greeting=f"Hi! I'm the {config['business']['name']} assistant. How can I help?"))
    response.headers["X-Robots-Tag"] = NOINDEX
    return response


def _site_demo(slug):
    """(business, prospect, pictured pages) for a prospect demo, or a
    visitor's copy of one, whose website was pictured; else a 404."""
    from demo import site_pictures
    business = get_business_by_slug(slug)
    prospect = prospect_of(business)
    pages = site_pictures(prospect["slug"]) if prospect else None
    if not pages:
        abort(404)
    return business, prospect, pages


@app.route("/demo/site/<slug>", methods=["GET"])
def demo_site(slug):
    """Our chat on the prospect's own website: full-page pictures of their
    pages (site_shots.py), a tab for each, and the chat widget over them.
    Pictures rather than a copy of the site: nothing of theirs runs and no
    link of theirs works, so it can't pass for the real site, and the bar
    across the top says what it is. Unlisted and noindex like /demo/b/."""
    business, prospect, pages = _site_demo(slug)
    shown = request.args.get("page", 0, type=int)
    shown = shown if 0 <= shown < len(pages) else 0
    response = make_response(render_template(
        "demo_site.html", business=business, prospect=prospect, pages=pages, shown=shown,
        is_demo=bool(business.get("is_demo"))))
    response.headers["X-Robots-Tag"] = NOINDEX
    return response


@app.route("/demo/site/<slug>/picture/<int:index>-<view>.jpg", methods=["GET"])
def demo_site_picture(slug, index, view):
    """One picture of the prospect's website: only files its site.json lists."""
    from demo import picture_path
    _business, prospect, _pages = _site_demo(slug)
    path = picture_path(prospect["slug"], index, view)
    if not path:
        abort(404)
    response = send_file(path, mimetype="image/jpeg", max_age=3600)
    response.headers["X-Robots-Tag"] = NOINDEX
    return response


@app.route("/demo/leave", methods=["GET"])
def demo_leave():
    """Give someone their own account back after a demo.

    Their demo tenant is left alone — the idle sweep takes it, the same as
    if they'd closed the tab. This only swaps the session back.
    """
    displaced = session.pop("displaced_user", None)
    version = session.pop("displaced_version", 0)
    if displaced:
        # With the version it signed in under: if the password changed
        # meanwhile, current_user ends this and they sign in again.
        session["user_email"] = displaced
        session["session_version"] = version
        log_web.info("Returned %s to their own account", displaced)
        return redirect(url_for("admin.dashboard"))
    return redirect(url_for("demo_picker"))


@app.route("/demo/<slug>", methods=["GET"])
def demo_page_legacy(slug):
    """The old address for the chat page. Kept working, not kept as truth.

    It's in the README, on the deployed site and in whatever bookmarks and
    links already exist; breaking those to tidy a name would be a poor
    trade. A 302 rather than a 301 because a permanent redirect is cached
    hard by browsers and is a genuine nuisance to take back.
    """
    return redirect(url_for("chat_page", slug=slug), code=302)


@app.route("/version", methods=["GET"])
def version():
    """Which commit is running: Render sets RENDER_GIT_COMMIT on each deploy.
    Answers "is the fix live yet?" in a second (2026-10-17: a fix was pushed,
    and a live test couldn't tell whether it had deployed). The short hash
    only; nothing else about the server."""
    commit = os.environ.get("RENDER_GIT_COMMIT", "")
    return {"commit": commit[:7] if re.fullmatch(r"[0-9a-f]{7,40}", commit) else "unknown"}


@app.route("/", methods=["GET"])
def index():
    return redirect(url_for("demo_picker"))

if __name__ == "__main__":
    # Local development only (Render runs gunicorn). Port 5001, not Flask's
    # default 5000: macOS's AirPlay Receiver listens on 5000 and answers a
    # browser with a bare 403 ("Access to 127.0.0.1 was denied"), which
    # looks exactly like the app refusing you (2026-09-29). LOCAL_PORT
    # overrides it.
    app.run(debug=True, port=int(os.environ.get("LOCAL_PORT", "5001")))