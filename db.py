# db.py — persistence layer for the SMS chatbot.
# All SQLite interactions live here. No other file writes SQL directly.
# Every function that reads or writes data accepts a business_id so records
# are always scoped to the correct business.

import os
import sqlite3
import json
from pathlib import Path
from datetime import datetime

import logging
log = logging.getLogger("db")
log_config = logging.getLogger("config")

# Anchored to this file's directory, not the working directory. A relative
# path meant that running a script from anywhere else silently CREATED a
# second, empty chatbot.db there and seeded into it — no error, no warning,
# and the real database untouched. A database you can create by accident is
# a database you can lose work in. DATA_DIR (paths.py) moves it onto a disk
# that survives deploys.
import paths
DB_PATH = paths.database()


def get_connection():
    """Open a SQLite connection with dict-style row access."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Create all tables if they don't exist. Safe to call on every startup."""
    conn = get_connection()

    # businesses — one row per client business. The lookup table that lets a
    # single server serve many businesses. twilio_number is nullable so a
    # business can exist in the DB before it has a Twilio number assigned
    # (e.g. a web-chat-only client, or during setup).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS businesses (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            name           TEXT    NOT NULL,
            slug           TEXT    UNIQUE NOT NULL,
            twilio_number  TEXT    UNIQUE,
            config_path    TEXT    NOT NULL,
            active         INTEGER DEFAULT 1,
            calendar_sync_token TEXT,
            documents_dirty INTEGER DEFAULT 0
        )
    """)

    # users — one row per person who can log into the admin.
    # business_id is NULL for operators (us), who see every business.
    # Owners have a business_id and are scoped to that one business.
    # Passwords are stored as bcrypt hashes, never plaintext.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            email          TEXT    UNIQUE NOT NULL,
            password_hash  TEXT    NOT NULL,
            business_id    INTEGER,
            is_operator    INTEGER DEFAULT 0,
            active         INTEGER DEFAULT 1,
            created_at     TEXT    NOT NULL,
            FOREIGN KEY (business_id) REFERENCES businesses(id)
        )
    """)
    # messages — append-only log of every turn per (phone, business).
    # business_id scopes history so Bob's customers never appear in the
    # bakery's conversation window and vice versa.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id  INTEGER NOT NULL,
            phone        TEXT    NOT NULL,
            role         TEXT    NOT NULL,
            content      TEXT    NOT NULL,
            source       TEXT    DEFAULT 'unknown',
            timestamp    TEXT    NOT NULL,
            FOREIGN KEY (business_id) REFERENCES businesses(id)
        )
    """)

    # appointments — one row per booked appointment/order.
    # The external_* fields record where this booking was mirrored (e.g. a
    # Google Calendar event), so it can be updated or removed there later.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS appointments (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id        INTEGER NOT NULL,
            phone              TEXT    NOT NULL,
            service            TEXT    NOT NULL,
            datetime           TEXT    NOT NULL,
            status             TEXT    DEFAULT 'booked',
            details            TEXT    DEFAULT '{}',
            external_event_id  TEXT,
            external_calendar  TEXT,
            sync_status        TEXT    DEFAULT 'none',
            calendar_changed   TEXT,
            FOREIGN KEY (business_id) REFERENCES businesses(id)
        )
    """)

    # conversation_state — exactly one row per (phone, business_id) pair.
    # Composite primary key means the same phone can have independent booking
    # flows with two different businesses simultaneously. INSERT OR REPLACE
    # updates in place when state changes.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversation_state (
            phone           TEXT NOT NULL,
            business_id     INTEGER NOT NULL,
            state           TEXT NOT NULL DEFAULT 'idle',
            pending_booking TEXT NOT NULL DEFAULT '{}',
            last_updated    TEXT NOT NULL,
            PRIMARY KEY (phone, business_id),
            FOREIGN KEY (business_id) REFERENCES businesses(id)
        )
    """)

    # config_overrides — owner-editable settings that override the YAML.
    # YAML is the initial state (onboarding); this table is the current state.
    # Storing overrides rather than a full config copy means a business
    # inherits any YAML improvements it hasn't explicitly overridden, and
    # keeps the difference between "as onboarded" and "as edited" visible.
    # `field` is a dotted path into the config: "business.phone",
    # "bot.persona_preset". `value` is JSON so lists (services, etc) work
    # alongside plain strings.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS config_overrides (
            business_id  INTEGER NOT NULL,
            field        TEXT    NOT NULL,
            value        TEXT    NOT NULL,
            updated_at   TEXT    NOT NULL,
            updated_by   TEXT,
            PRIMARY KEY (business_id, field),
            FOREIGN KEY (business_id) REFERENCES businesses(id)
        )
    """)

    # notifications — telling a customer their appointment moved or was
    # cancelled (2026-09-28). An outbox, not a fire-and-forget send: the web
    # chat has no way to push, so a notice waits here as 'pending' until the
    # customer's chat window picks it up, and the owner's appointment page
    # reads this table to say what was sent, when, or why not.
    #   status: pending    waiting for the customer's chat to collect it
    #           delivered  shown to the customer (and added to `messages`)
    #           superseded replaced by a later change before delivery
    #           not_sent   no way to reach them (see `reason`)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id     INTEGER NOT NULL,
            appointment_id  INTEGER NOT NULL,
            recipient       TEXT    NOT NULL,
            channel         TEXT    NOT NULL,
            kind            TEXT    NOT NULL,
            body            TEXT    NOT NULL,
            status          TEXT    NOT NULL,
            reason          TEXT,
            created_at      TEXT    NOT NULL,
            delivered_at    TEXT,
            FOREIGN KEY (business_id) REFERENCES businesses(id),
            FOREIGN KEY (appointment_id) REFERENCES appointments(id)
        )
    """)

    # documents — the RAG knowledge base, one row per section.
    # Markdown files under documents/<slug>/ are the seed; this table is
    # authoritative once imported. Same relationship YAML has to
    # config_overrides, and for the same reason: the deployed filesystem is
    # ephemeral, so anything an owner edits must live in the database.
    # Storing sections separately rather than one blob means chunk boundaries
    # are exactly section boundaries — more predictable than inferring them
    # from a regex over free-form Markdown.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id  INTEGER NOT NULL,
            position     INTEGER NOT NULL DEFAULT 0,
            title        TEXT    NOT NULL,
            body         TEXT    NOT NULL,
            updated_at   TEXT    NOT NULL,
            updated_by   TEXT,
            FOREIGN KEY (business_id) REFERENCES businesses(id)
        )
    """)

    # document_versions — previous content, kept on every save.
    # A bad document edit degrades every answer and, unlike a wrong phone
    # number, gives no obvious sign of what broke. Being able to see and
    # revert previous versions is cheap insurance.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS document_versions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            document_id  INTEGER NOT NULL,
            title        TEXT    NOT NULL,
            body         TEXT    NOT NULL,
            saved_at     TEXT    NOT NULL,
            saved_by     TEXT,
            FOREIGN KEY (document_id) REFERENCES documents(id)
        )
    """)

    # published_snapshot — the sections as last published, one JSON list per
    # business. "Discard changes" restores them: an owner who previews an
    # edit and doesn't like the answers gets the old wording back without
    # having to remember it. Taken whenever a business is marked clean
    # (Publish, demo clone, import), and on the first edit of a clean
    # business that has none yet.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS published_snapshot (
            business_id  INTEGER PRIMARY KEY,
            sections     TEXT    NOT NULL,
            taken_at     TEXT    NOT NULL
        )
    """)

    # upload_proposals — changes proposed from an owner's photo, waiting for
    # them to review. One pending set per business (a new upload replaces
    # it), deleted once applied or cancelled. The photo isn't stored; only
    # what was read from it.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS upload_proposals (
            business_id    INTEGER PRIMARY KEY,
            created_at     TEXT    NOT NULL,
            created_by     TEXT,
            transcription  TEXT    NOT NULL,
            changes        TEXT    NOT NULL
        )
    """)

    # geocode_cache — addresses already resolved, so a repeat booking to the
    # same street doesn't pay for a second lookup. Keyed by the query plus
    # its viewport bias, because the same string biased differently is a
    # different question. A row with result NULL is a remembered miss.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS geocode_cache (
            query      TEXT PRIMARY KEY,
            result     TEXT,
            fetched_at TEXT NOT NULL
        )
    """)

    # geocode_usage — how many geocoding calls each business has spent today.
    # The limit lives here rather than in Google's console because a vendor
    # quota is per-project, often not adjustable, and tells you about it by
    # failing inside a customer's booking. This one is per-business, always
    # adjustable, and resets at midnight by virtue of the date being part of
    # the key — no cleanup job, and yesterday's rows are free history.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS geocode_usage (
            usage_key TEXT    NOT NULL,
            day       TEXT    NOT NULL,
            calls     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (usage_key, day)
        )
    """)

    # model_spend — what the model cost each demo, and all demos together,
    # per day (budget.py). Same shape as geocode_usage: the date is part of
    # the key, so a day starts at zero with no cleanup job. Millionths of a
    # dollar, as an integer, so adding many small calls never drifts.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_spend (
            spend_key     TEXT    NOT NULL,
            day           TEXT    NOT NULL,
            micro_dollars INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (spend_key, day)
        )
    """)

    # usage_ledger — one row per model call (usage.py, notes/spend_caps.md):
    # who it was for, what it was for, the tokens the API reported and what
    # they cost, in millionths of a dollar. One row per call rather than a
    # running total, so a conversation's cost can be read back and a spike
    # traced to when it happened. No message text, names or numbers.
    # billable = 0 for evals: recorded, never counted against a budget.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS usage_ledger (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id        INTEGER,
            month              TEXT    NOT NULL,
            created_at         TEXT    NOT NULL,
            purpose            TEXT    NOT NULL,
            label              TEXT    NOT NULL,
            billable           INTEGER NOT NULL DEFAULT 1,
            model              TEXT    NOT NULL,
            input_tokens       INTEGER NOT NULL DEFAULT 0,
            output_tokens      INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            micro_dollars      INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS usage_ledger_month "
                 "ON usage_ledger (business_id, month)")

    # usage_alerts — each alert sent, so "once a month" (or "once an hour")
    # is a primary key, not a hope. business_id 0 is the whole account.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS usage_alerts (
            business_id INTEGER NOT NULL,
            period      TEXT    NOT NULL,
            kind        TEXT    NOT NULL,
            created_at  TEXT    NOT NULL,
            PRIMARY KEY (business_id, period, kind)
        )
    """)

    # rate_limits — fixed-window counters for public endpoints. In SQLite
    # rather than memory because gunicorn workers don't share memory and the
    # container restarts; a counter that resets with the process is not a
    # limit.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rate_limits (
            bucket       TEXT    NOT NULL,
            window_start INTEGER NOT NULL,
            count        INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (bucket, window_start)
        )
    """)

    # support_requests — an owner (or demo visitor) asking the operator for
    # help, from the Help page. The app attaches the context itself (which
    # business, which page, the error reference, the app version) as JSON,
    # because "the menu thing is broken" can't be acted on without it.
    # business_name is a copy, not a lookup: a demo visitor's report is
    # worth keeping after the idle sweep deletes their sandbox. contact is
    # only set when the sender has no real login email (a demo visitor who
    # chose to leave one). Resolved requests are pruned (prune_personal_data).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS support_requests (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id    INTEGER,
            business_name  TEXT,
            user_email     TEXT,
            contact        TEXT,
            is_demo        INTEGER DEFAULT 0,
            message        TEXT    NOT NULL,
            context        TEXT    NOT NULL,
            status         TEXT    NOT NULL DEFAULT 'open',
            alert          TEXT,
            created_at     TEXT    NOT NULL,
            resolved_at    TEXT,
            resolved_by    TEXT,
            reply          TEXT
        )
    """)

    # assistant_turns — the owner assistant on the Help page (assistant.py).
    # One row per message, owner or assistant, per person per business; the
    # last few are the conversation the next reply sees. Owners' own words
    # about their own business, never customer data. `handoff` holds the
    # summary when the assistant offered to pass the question to support.
    # `actions` (JSON) records any draft change the assistant made.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS assistant_turns (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id  INTEGER,
            user_email   TEXT    NOT NULL,
            role         TEXT    NOT NULL,
            content      TEXT    NOT NULL,
            handoff      TEXT,
            actions      TEXT,
            created_at   TEXT    NOT NULL
        )
    """)

    # time_blocks — time the owner has blocked off (Calendar page): a whole
    # day, several days, or specific hours. starts_at/ends_at are business-
    # local "YYYY-MM-DD HH:MM", ends_at exclusive (a whole day ends at the
    # next midnight). Read by config.load_config into the scheduling
    # settings; see booking_control.py.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS time_blocks (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id  INTEGER NOT NULL,
            starts_at    TEXT    NOT NULL,
            ends_at      TEXT    NOT NULL,
            all_day      INTEGER NOT NULL DEFAULT 0,
            note         TEXT,
            created_by   TEXT,
            created_at   TEXT    NOT NULL
        )
    """)

    # --- migrations -------------------------------------------------------
    # CREATE TABLE IF NOT EXISTS is a no-op once a table exists, so a new
    # column on an existing table needs an explicit ALTER. Guarded by an
    # inspection rather than a try/except so a genuine error still surfaces.
    _add_column_if_missing(conn, "appointments", "address_check", "TEXT")
    # Who the booking is for (2026-09-26). Its own column, not a key in
    # `details`: every business needs it, and the portal, the calendar event
    # and future notifications all read it. Nullable: appointments booked
    # before it existed show "—". Personal data with the same lifetime as the
    # phone number beside it: kept while the appointment is.
    _add_column_if_missing(conn, "appointments", "customer_name", "TEXT")
    # Whether the business was emailed about it (booking_email.py): sent,
    # sending or failed; NULL when nobody is listed to be told.
    _add_column_if_missing(conn, "appointments", "owner_email", "TEXT")

    # Demo tenancy. A visitor to the public demo gets their own throwaway
    # business, cloned from a template, so they can edit settings and watch
    # the bot change without touching a real client's data. These columns are
    # what make such a row tellable from a real one:
    #   is_demo        the flag every listing and destructive path checks
    #   demo_of        which business it was cloned from
    #   created_at     when the clone was made
    #   last_seen_at   last visitor activity — what the idle sweep reads
    #   rag_collection the Chroma collection this business retrieves from.
    #     A fresh clone points at its template's collection, so cloning costs
    #     no embedding calls; it moves to one of its own only if the visitor
    #     publishes a knowledge-base change. Reading the collection name from
    #     a column rather than deriving it means two businesses can share a
    #     collection deliberately, which deriving it could never express.
    _add_column_if_missing(conn, "businesses", "is_demo", "INTEGER DEFAULT 0")
    _add_column_if_missing(conn, "businesses", "demo_of", "INTEGER")
    _add_column_if_missing(conn, "businesses", "created_at", "TEXT")
    _add_column_if_missing(conn, "businesses", "last_seen_at", "TEXT")
    _add_column_if_missing(conn, "businesses", "rag_collection", "TEXT")

    # A revision counter per conversation, so a slow turn can't overwrite a
    # fast one. Every write bumps it; a writer that read revision N refuses
    # to write once someone else has made it N+1. Without this, one request
    # that hung for two minutes on a calendar call came back and restored a
    # two-minute-old booking, silently undoing three of the customer's
    # answers. See notes/debugging_lessons.md.
    # How an upload was read: photo, pdf_text, pdf_scan (photo_import).
    _add_column_if_missing(conn, "upload_proposals", "source", "TEXT DEFAULT 'photo'")
    # Text in a PDF nobody can see, set aside (JSON list; photo_import.page_runs).
    _add_column_if_missing(conn, "upload_proposals", "hidden", "TEXT")
    # Where a web import was read from (web_import.read_page's final URL).
    _add_column_if_missing(conn, "upload_proposals", "origin", "TEXT")

    _add_column_if_missing(conn, "conversation_state", "revision",
                           "INTEGER NOT NULL DEFAULT 0")

    # A session carries the version it signed in under; changing the
    # password bumps it, so every other session ends (password reset,
    # 2026-10-23). Before, a session lived until its idle timeout whatever
    # happened to the password: the cookie held only an email.
    _add_column_if_missing(conn, "users", "session_version",
                           "INTEGER NOT NULL DEFAULT 0")
    # Password reset links: only a hash of each is kept, so a copy of the
    # database can't be used to reset anyone's password.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS password_resets (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            token_hash  TEXT    NOT NULL UNIQUE,
            created_at  TEXT    NOT NULL,
            expires_at  TEXT    NOT NULL,
            used_at     TEXT,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
    """)

    # billing — what each business pays, and what Stripe last told us about
    # it (billing.py, notes/billing.md). The terms (price, first bill date, note)
    # are the operator's, set per business; everything from stripe_customer
    # down is written only by Stripe's signed webhook. Card details are never
    # here: Stripe's own pages take them.
    #   status            Stripe's word for the subscription: trialing,
    #                     active, past_due, canceled... (billing.STATUS_WORDS)
    #   stripe_synced_at  the creation time of the subscription event last
    #                     applied, so an older one arriving late is ignored
    #   livemode          1 if that event was real money, 0 test mode
    conn.execute("""
        CREATE TABLE IF NOT EXISTS billing (
            business_id          INTEGER PRIMARY KEY,
            price_cents          INTEGER,
            first_bill_on        TEXT,
            note                 TEXT,
            updated_at           TEXT,
            updated_by           TEXT,
            stripe_customer      TEXT,
            stripe_subscription  TEXT,
            status               TEXT,
            trial_end            TEXT,
            period_end           TEXT,
            cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
            livemode             INTEGER,
            stripe_synced_at     INTEGER,
            last_payment         TEXT,
            last_payment_at      TEXT,
            last_payment_cents   INTEGER,
            FOREIGN KEY (business_id) REFERENCES businesses(id)
        )
    """)
    # A database that made this table while the column was still called
    # free_until (one afternoon's development copy) gets the column too.
    _add_column_if_missing(conn, "billing", "first_bill_on", "TEXT")
    # When a scheduled cancellation takes effect (Stripe's cancel_at).
    _add_column_if_missing(conn, "billing", "cancel_at", "TEXT")
    # Each Stripe event handled, by id: Stripe sends an event again until it
    # hears a 200, sometimes after it already did.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stripe_events (
            id           TEXT PRIMARY KEY,
            type         TEXT NOT NULL,
            business_id  INTEGER,
            received_at  TEXT NOT NULL
        )
    """)

    conn.commit()
    conn.close()
    log.info("Database ready.")


def _add_column_if_missing(conn, table, column, declaration):
    """Add a column to an existing table, once. Safe to run on every boot."""
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column in existing:
        return
    log.info("Adding column %s.%s", table, column)
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


# ---------------------------------------------------------------------------
# Business lookup
# ---------------------------------------------------------------------------

def get_business_by_number(twilio_number):
    """Return the active business row matching a Twilio 'To' number, or None.

    Used by the /sms (and future /voice) endpoint to identify which business
    a webhook is for.
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM businesses WHERE twilio_number = ? AND active = 1",
        (twilio_number,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_business_by_slug(slug):
    """Return the active business row matching a URL slug, or None.

    Used by the /webchat/<slug> endpoint to identify the business from the URL.
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM businesses WHERE slug = ? AND active = 1",
        (slug,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def add_business(name, slug, config_path, twilio_number=None, *,
                 is_demo=False, demo_of=None, rag_collection=None):
    """Register a new business and return its id.

    twilio_number is optional — a business can be added before its Twilio
    number is assigned (e.g. during setup or for web-chat-only clients).

    The keyword-only arguments are for demo clones (see demo.py) and default
    to the values a real client wants, so no existing caller changes.
    rag_collection defaults to the slug — the behaviour before the column
    existed — rather than to NULL, so nothing has to cope with a missing one.
    """
    from datetime import datetime as _dt
    conn = get_connection()
    cursor = conn.execute(
        """
        INSERT INTO businesses (name, slug, twilio_number, config_path,
                                is_demo, demo_of, rag_collection,
                                created_at, last_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (name, slug, twilio_number, config_path,
         1 if is_demo else 0, demo_of, rag_collection or slug,
         _dt.now().isoformat(), _dt.now().isoformat())
    )
    business_id = cursor.lastrowid
    conn.commit()
    conn.close()
    log.info(f"Registered business: '{name}' (id={business_id}, slug={slug})")
    return business_id

def clear_config_override(business_id, field):
    """Remove an override so the field falls back to the YAML value."""
    conn = get_connection()
    conn.execute(
        "DELETE FROM config_overrides WHERE business_id = ? AND field = ?",
        (business_id, field)
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

def save_message(phone, role, content, business_id, source="unknown"):
    """Append one message turn to the log.

    `source` records which layer produced an assistant reply — 'rule',
    'llm', or 'scheduler' — so we can later measure how much traffic each
    layer handles. Customer messages use 'customer'.
    """
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO messages (business_id, phone, role, content, source, timestamp)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (business_id, phone, role, content, source, datetime.now().isoformat())
    )
    conn.commit()
    conn.close()


def chat_transcript(phone, business_id, limit=40):
    """The last `limit` messages of one chat, oldest first, for re-showing
    it after a page reload: [{"role": "user"|"assistant", "content",
    "notice": True for a message the business sent unasked}]."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT role, content, source FROM messages WHERE phone = ? AND business_id = ? "
        "ORDER BY id DESC LIMIT ?", (phone, business_id, limit)).fetchall()
    conn.close()
    return [{"role": r["role"], "content": r["content"],
             "notice": r["source"] == "notification"} for r in reversed(rows)]


# Replies the Q&A model didn't write, or wrote from a tool's answer: the
# booking flow's, a keyword rule's, an owner's notice, and Q&A replies that
# used a tool. Claude Haiku 5.5 (2026-10-22) took them back as its own
# mistakes ("I need to correct my last message: I can't actually place or
# confirm appointments"); llm.get_llm_reply is told which ones they are.
OTHERS_WROTE = ("scheduler", "rule", "notification", "llm_tool")


def replies_by_others(phone, business_id, limit=10):
    """The assistant messages among the last `limit` that OTHERS_WROTE wrote."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT role, content, source FROM messages WHERE phone = ? AND business_id = ? "
        "ORDER BY id DESC LIMIT ?", (phone, business_id, limit)).fetchall()
    conn.close()
    return [r["content"] for r in reversed(rows)
            if r["role"] == "assistant" and r["source"] in OTHERS_WROTE]


def get_recent_messages(phone, business_id, limit=10):
    """Return the last `limit` turns for this (phone, business) as a list of
    {role, content} dicts — in chronological order, ready for the Claude API.
    """
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT role, content FROM messages
        WHERE phone = ? AND business_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (phone, business_id, limit)
    ).fetchall()
    conn.close()
    # Fetched newest-first; reverse so Claude sees chronological order.
    rows = list(reversed(rows))
    return [{"role": r["role"], "content": r["content"]} for r in rows]


# ---------------------------------------------------------------------------
# Appointments
# ---------------------------------------------------------------------------

def save_appointment(phone, service, when, business_id, details=None,
                     external_event_id=None, external_calendar=None,
                     sync_status="none", address_check=None,
                     customer_name=None):
    """Write a completed booking. Returns its id.

    The external_* fields record where this booking was mirrored, so it can
    be updated or removed there later (e.g. on cancellation).
    """
    import json as _json
    conn = get_connection()
    cursor = conn.execute(
        """
        INSERT INTO appointments
            (business_id, phone, service, datetime, status, details,
             external_event_id, external_calendar, sync_status, address_check,
             customer_name)
        VALUES (?, ?, ?, ?, 'booked', ?, ?, ?, ?, ?, ?)
        """,
        (business_id, phone, service, when, _json.dumps(details or {}),
         external_event_id, external_calendar, sync_status,
         _json.dumps(address_check) if address_check else None,
         customer_name or None)
    )
    conn.commit()
    conn.close()
    return cursor.lastrowid


def set_owner_email(appointment_id, status):
    """Whether the business was emailed about this booking."""
    conn = get_connection()
    conn.execute("UPDATE appointments SET owner_email = ? WHERE id = ?",
                 (status, appointment_id))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Conversation state
# ---------------------------------------------------------------------------

def get_state(phone, business_id):
    """Return the current booking state for this (phone, business) pair.

    Returns {'state': 'idle', 'pending': {}} if no row exists yet — the
    default starting state for any new customer.
    """
    conn = get_connection()
    row = conn.execute(
        """
        SELECT state, pending_booking, revision FROM conversation_state
        WHERE phone = ? AND business_id = ?
        """,
        (phone, business_id)
    ).fetchone()
    conn.close()
    if row:
        return {
            "state": row["state"],
            "pending": json.loads(row["pending_booking"]),
            "revision": row["revision"] or 0,
        }
    # revision 0 for a conversation that doesn't exist yet: a writer holding
    # 0 will still lose to anyone who has since created the row, because
    # creating it writes revision 1.
    return {"state": "idle", "pending": {}, "revision": 0}

# ---------------------------------------------------------------------------
# Admin queries
# ---------------------------------------------------------------------------

def get_business_by_id(business_id):
    """Return the business row for an id, or None.

    Exists so the config loader can stamp a business's immutable slug onto
    the config it hands out.
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM businesses WHERE id = ?", (business_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def get_all_businesses(include_demo=False):
    """Return businesses ordered by name. Used by the admin dashboard.

    Demo clones are excluded by default. An operator's dashboard lists every
    business there is, and a public demo can mint one per visitor — left in,
    the list of real clients would be buried under throwaways within a day.
    Callers that genuinely want them (the idle sweep, operator tooling) ask.
    """
    conn = get_connection()
    sql = "SELECT * FROM businesses"
    if not include_demo:
        sql += " WHERE COALESCE(is_demo, 0) = 0"
    rows = conn.execute(sql + " ORDER BY name").fetchall()
    conn.close()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Demo tenancy
# ---------------------------------------------------------------------------
# Rows created for a visitor to the public demo, and the machinery for taking
# them away again. Everything here refuses to touch a business that isn't
# flagged as a demo.

def touch_business(business_id):
    """Record that someone just interacted with this business.

    The idle sweep reads this column, so anything a visitor does that should
    keep their demo alive has to come through here. Kept cheap — one UPDATE,
    no read — because it runs on every inbound message.
    """
    from datetime import datetime as _dt
    conn = get_connection()
    conn.execute("UPDATE businesses SET last_seen_at = ? WHERE id = ?",
                 (_dt.now().isoformat(), business_id))
    conn.commit()
    conn.close()


def set_rag_collection(business_id, collection):
    """Point a business at a vector collection by name.

    Used when a demo clone stops sharing its template's collection — see
    demo.fork_collection. Not owner-editable and not exposed in settings: a
    business that retrieves from the wrong collection answers confidently out
    of someone else's knowledge base.
    """
    conn = get_connection()
    conn.execute("UPDATE businesses SET rag_collection = ? WHERE id = ?",
                 (collection, business_id))
    conn.commit()
    conn.close()
    log.info("Business %s now retrieves from collection %r",
             business_id, collection)


def get_demo_businesses(idle_before=None):
    """Return demo businesses, optionally only those idle since a timestamp.

    idle_before is an ISO timestamp string; rows whose last_seen_at is older
    (or missing, which means a clone that was never used) come back. String
    comparison is correct here because ISO timestamps sort lexically — the
    one property of that format worth relying on.
    """
    conn = get_connection()
    sql = "SELECT * FROM businesses WHERE COALESCE(is_demo, 0) = 1"
    params = []
    if idle_before is not None:
        sql += " AND COALESCE(last_seen_at, created_at, '') < ?"
        params.append(idle_before)
    rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    conn.close()
    return [dict(row) for row in rows]


# Every table that stores rows scoped to one business, and the column that
# scopes them. Listed explicitly rather than discovered, so that adding a
# tenant-scoped table without thinking about teardown shows up as a review
# question here instead of as a demo that leaves rows behind forever.
_TENANT_TABLES = (
    # notifications first: its rows point at appointments.
    ("notifications",      "business_id"),
    ("messages",           "business_id"),
    ("appointments",       "business_id"),
    ("conversation_state", "business_id"),
    ("config_overrides",   "business_id"),
    ("published_snapshot", "business_id"),
    ("upload_proposals",   "business_id"),
    ("assistant_turns",    "business_id"),
    ("time_blocks",        "business_id"),
    ("usage_ledger",       "business_id"),
    ("usage_alerts",       "business_id"),
    ("users",              "business_id"),
)


def delete_business(business_id, *, force=False):
    """Delete a demo business and every row scoped to it. Returns the counts.

    Refuses anything not flagged is_demo unless force is passed, and nothing
    in the sweep passes force. This fails closed on purpose, for the same
    reason the calendar's tenancy filter does: refusing wrongly leaves a stale
    demo row lying about, deleting wrongly destroys a client's whole history.
    Those are not the same size of mistake, so the code should not treat them
    as one.

    SQLite does not enforce foreign keys unless asked per-connection, so the
    cascade here is written out rather than assumed. document_versions hangs
    off documents by id, not business_id, so it goes first — after the
    documents rows are gone there is no way left to find it.
    """
    row = get_business_by_id(business_id)
    if not row:
        return None
    if not row.get("is_demo") and not force:
        log.warning("Refused to delete business %s (%s) — not a demo",
                    business_id, row["name"])
        return None

    conn = get_connection()
    deleted = {}

    doc_ids = [r["id"] for r in conn.execute(
        "SELECT id FROM documents WHERE business_id = ?", (business_id,)
    )]
    if doc_ids:
        marks = ",".join("?" * len(doc_ids))
        cur = conn.execute(
            f"DELETE FROM document_versions WHERE document_id IN ({marks})",
            doc_ids)
        deleted["document_versions"] = cur.rowcount
    cur = conn.execute("DELETE FROM documents WHERE business_id = ?",
                       (business_id,))
    deleted["documents"] = cur.rowcount

    for table, column in _TENANT_TABLES:
        cur = conn.execute(f"DELETE FROM {table} WHERE {column} = ?",
                           (business_id,))
        deleted[table] = cur.rowcount

    # geocode_usage is keyed by the business id as a string, not an integer
    # column — it also accepts a slug, so the key is text.
    cur = conn.execute("DELETE FROM geocode_usage WHERE usage_key = ?",
                       (str(business_id),))
    deleted["geocode_usage"] = cur.rowcount

    # geocode_cache is deliberately left alone: it is keyed by the address
    # asked about, not by who asked, and a resolved address stays resolved.
    # rate_limits is left to prune_rate_limits — its rows expire by window.

    # Support requests outlive the business (a demo visitor's bug report is
    # still a bug); they keep the name they were filed under.
    conn.execute("UPDATE support_requests SET business_id = NULL WHERE business_id = ?",
                 (business_id,))

    cur = conn.execute("DELETE FROM businesses WHERE id = ?", (business_id,))
    deleted["businesses"] = cur.rowcount

    conn.commit()
    conn.close()
    log.info("Deleted business %s (%s): %s", business_id, row["slug"],
             ", ".join(f"{k}={v}" for k, v in deleted.items() if v))
    return deleted

def get_config_overrides(business_id):
    """Return {dotted_field: value} of owner edits for this business."""
    import json as _json
    conn = get_connection()
    rows = conn.execute(
        "SELECT field, value FROM config_overrides WHERE business_id = ?",
        (business_id,)
    ).fetchall()
    conn.close()
    return {r["field"]: _json.loads(r["value"]) for r in rows}


def set_config_override(business_id, field, value, updated_by=None):
    """Store an owner edit. Upsert — one row per (business, field)."""
    import json as _json
    from datetime import datetime as _dt

    conn = get_connection()
    conn.execute(
        """
        INSERT OR REPLACE INTO config_overrides
            (business_id, field, value, updated_at, updated_by)
        VALUES (?, ?, ?, ?, ?)
        """,
        (business_id, field, _json.dumps(value), _dt.now().isoformat(), updated_by)
    )
    conn.commit()
    conn.close()
    log_config.info(f"{updated_by or 'unknown'} set {field} for business {business_id}")


def get_conversation_list(business_id):
    """Return one summary row per unique phone number for a business.

    Each row includes the phone number, total message count, timestamp of
    the last message, and a preview of the last message content.
    Used by the admin conversation list view.
    """
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT
            phone,
            COUNT(*) as message_count,
            MAX(timestamp) as last_message_time,
            (
                SELECT content FROM messages m2
                WHERE m2.phone = m1.phone AND m2.business_id = m1.business_id
                ORDER BY id DESC LIMIT 1
            ) as last_content
        FROM messages m1
        WHERE business_id = ?
        GROUP BY phone
        ORDER BY last_message_time DESC
        """,
        (business_id,)
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_conversation(business_id, phone):
    """Return all messages for a specific (business, phone) pair in order.

    Used by the admin conversation detail view.
    """
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT role, content, timestamp FROM messages
        WHERE business_id = ? AND phone = ?
        ORDER BY id ASC
        """,
        (business_id, phone)
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]

def get_appointments(business_id, status=None):
    """Return all appointments for a business, newest first.

    Optional `status` filter ('booked', 'cancelled', etc.). None returns all.
    Used by the admin appointments view.
    """
    conn = get_connection()
    if status:
        rows = conn.execute(
            """
            SELECT * FROM appointments
            WHERE business_id = ? AND status = ?
            ORDER BY datetime DESC
            """,
            (business_id, status)
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM appointments
            WHERE business_id = ?
            ORDER BY datetime DESC
            """,
            (business_id,)
        ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def set_state(phone, business_id, state, pending=None, expect_revision=None):
    """Upsert the booking state for this (phone, business) pair.

    Returns the new revision number, or None if the write was refused.

    expect_revision is optimistic concurrency. Pass the revision you read at
    the start of the turn and the write only lands if nobody has written
    since; pass None and it writes unconditionally, which is what callers
    outside a conversation turn want.

    Why it exists: one web-chat request hung for 116 seconds inside a
    Google Calendar call. While it hung the customer sent three more
    messages, each of which was handled correctly. Then the slow one
    finished and wrote its two-minute-old pending dict over the top,
    deleting two answers the customer had given in the meantime and asking
    a question they'd already answered. A last-writer-wins state machine
    isn't a state machine, it's a race.
    """
    if pending is None:
        pending = {}
    conn = get_connection()
    try:
        if expect_revision is not None:
            row = conn.execute(
                "SELECT revision FROM conversation_state "
                "WHERE phone = ? AND business_id = ?",
                (phone, business_id),
            ).fetchone()
            current = (row["revision"] or 0) if row else 0
            if current != expect_revision:
                log.warning(
                    "Refusing a stale state write for %s/%s "
                    "(held revision %s, current is %s)",
                    business_id, phone, expect_revision, current)
                return None
            new_revision = current + 1
        else:
            row = conn.execute(
                "SELECT revision FROM conversation_state "
                "WHERE phone = ? AND business_id = ?",
                (phone, business_id),
            ).fetchone()
            new_revision = ((row["revision"] or 0) if row else 0) + 1

        conn.execute(
            """
            INSERT OR REPLACE INTO conversation_state
                (phone, business_id, state, pending_booking, last_updated,
                 revision)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (phone, business_id, state, json.dumps(pending),
             datetime.now().isoformat(), new_revision)
        )
        conn.commit()
        return new_revision
    finally:
        conn.close()

def get_appointment(appointment_id):
    """Return a single appointment as a dict, or None."""
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM appointments WHERE id = ?", (appointment_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def cancel_appointment(appointment_id):
    """Mark an appointment cancelled. Soft delete — the row stays for the record."""
    conn = get_connection()
    conn.execute(
        "UPDATE appointments SET status = 'cancelled', sync_status = 'deleted' "
        "WHERE id = ?",
        (appointment_id,)
    )
    conn.commit()
    conn.close()

def get_appointment_by_event_id(event_id, business_id=None):
    """Find the appointment mirroring a given calendar event, or None.

    business_id scopes the search to one business. Reconcile always passes
    it: an event on one business's calendar must never touch another's
    appointment.
    """
    conn = get_connection()
    if business_id is None:
        row = conn.execute(
            "SELECT * FROM appointments WHERE external_event_id = ?", (event_id,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM appointments WHERE external_event_id = ? "
            "AND business_id = ?", (event_id, business_id)
        ).fetchone()
    conn.close()
    return dict(row) if row else None


def mark_calendar_change(appointment_id, description):
    """Record that this appointment was changed in the calendar, not the bot."""
    conn = get_connection()
    conn.execute(
        "UPDATE appointments SET calendar_changed = ? WHERE id = ?",
        (description, appointment_id)
    )
    conn.commit()
    conn.close()


def reschedule_appointment(appointment_id, new_datetime):
    """Change an appointment's time."""
    conn = get_connection()
    conn.execute(
        "UPDATE appointments SET datetime = ? WHERE id = ?",
        (new_datetime, appointment_id)
    )
    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# Notifications (see the table's comment in init_db)
# ---------------------------------------------------------------------------

def add_notification(business_id, appointment_id, recipient, channel, kind,
                     body, status, created_at, reason=None):
    """Record a notification. Returns its id.

    A new notice for an appointment supersedes any still-pending one for the
    same appointment: an owner who moves a booking twice in a minute sends
    the customer the latest time, not two messages with the first one wrong.
    """
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE notifications SET status = 'superseded' "
            "WHERE appointment_id = ? AND status = 'pending'",
            (appointment_id,))
        cur = conn.execute(
            """INSERT INTO notifications
                   (business_id, appointment_id, recipient, channel, kind,
                    body, status, reason, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (business_id, appointment_id, recipient, channel, kind, body,
             status, reason, created_at))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def collect_notifications(business_id, recipient, delivered_at):
    """Hand over a web-chat customer's pending notices, and mark them delivered.

    Each is also added to the conversation log, so the owner's Conversations
    page shows what the customer was told, in order. Returns
    [{"id", "body"}], oldest first.
    """
    conn = get_connection()
    try:
        rows = conn.execute(
            """SELECT id, body FROM notifications
               WHERE business_id = ? AND recipient = ? AND status = 'pending'
               ORDER BY id""",
            (business_id, recipient)).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE notifications SET status = 'delivered', delivered_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (delivered_at, row["id"]))
            conn.execute(
                """INSERT INTO messages (business_id, phone, role, content,
                                         source, timestamp)
                   VALUES (?, ?, 'assistant', ?, 'notification', ?)""",
                (business_id, recipient, row["body"], datetime.now().isoformat()))
        conn.commit()
        return [{"id": r["id"], "body": r["body"]} for r in rows]
    finally:
        conn.close()


def notifications_for_appointment(appointment_id):
    """Every notice about one appointment, newest first, for the owner."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM notifications WHERE appointment_id = ? ORDER BY id DESC",
            (appointment_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_sync_token(business_id):
    """Return the stored calendar sync token, or None for a full resync."""
    conn = get_connection()
    row = conn.execute(
        "SELECT calendar_sync_token FROM businesses WHERE id = ?", (business_id,)
    ).fetchone()
    conn.close()
    return row["calendar_sync_token"] if row else None


def set_sync_token(business_id, token):
    """Store the sync token returned by the last calendar poll."""
    conn = get_connection()
    conn.execute(
        "UPDATE businesses SET calendar_sync_token = ? WHERE id = ?",
        (token, business_id)
    )
    conn.commit()
    conn.close()

# Long enough that guessing is hopeless, short enough that nobody reaches
# for a sticky note. Length alone, deliberately: composition rules ("one
# capital, one symbol") push people toward Password1! and stop them using a
# passphrase, which is both stronger and easier to remember.
MIN_PASSWORD_LENGTH = int(os.environ.get("MIN_PASSWORD_LENGTH", "12"))


def password_problem(password, email=""):
    """Why this password can't be used, or None if it's fine.

    Returns a sentence meant to be shown to a person, not a code.
    """
    if not password or len(password) < MIN_PASSWORD_LENGTH:
        return (f"Passwords need at least {MIN_PASSWORD_LENGTH} characters. "
                f"A short sentence you'll remember works well.")
    if email and password.strip().lower() == email.strip().lower():
        return "The password can't be the same as the email address."
    if password.strip().lower() in ("password", "changeme", "letmein",
                                    "admin", "secret", "password123",
                                    "administrator", "qwertyuiop"):
        return "That password is one of the first anyone would try."
    return None


def create_user(email, password, business_id=None, is_operator=False):
    """Create a user with a bcrypt-hashed password.
    business_id=None + is_operator=True → operator, sees all businesses.
    business_id=N   + is_operator=False → owner, scoped to that business.

    Raises ValueError on a password that shouldn't be allowed. Raising
    rather than warning because this is the only place accounts are made:
    a warning here would be a weak password created anyway, with a line in
    a log nobody reads.
    """
    problem = password_problem(password, email)
    if problem:
        raise ValueError(problem)

    import bcrypt
    from datetime import datetime as _dt

    pw_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())

    conn = get_connection()
    cursor = conn.execute(
        """
        INSERT INTO users (email, password_hash, business_id, is_operator, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (email.lower().strip(), pw_hash.decode("utf-8"), business_id,
            1 if is_operator else 0, _dt.now().isoformat())
    )
    user_id = cursor.lastrowid
    conn.commit()
    conn.close()
    log.info(f"Created user {email} (id={user_id}, operator={is_operator})")
    return user_id


def get_user_by_email(email):
    """Return an active user by email, or None."""
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM users WHERE email = ? AND active = 1",
        (email.lower().strip(),)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


RESET_MINUTES = 30


def _token_hash(token):
    import hashlib
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def create_password_reset(user_id):
    """A new one-time reset token for this user (the only copy is returned;
    its hash is stored). Any earlier unused link of theirs stops working."""
    import secrets
    from datetime import datetime as _dt, timedelta as _td
    token = secrets.token_urlsafe(32)
    now = _dt.utcnow()
    conn = get_connection()
    conn.execute("UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                 (now.isoformat(), user_id))
    conn.execute("INSERT INTO password_resets (user_id, token_hash, created_at, expires_at) "
                 "VALUES (?, ?, ?, ?)",
                 (user_id, _token_hash(token), now.isoformat(),
                  (now + _td(minutes=RESET_MINUTES)).isoformat()))
    conn.commit()
    conn.close()
    return token


def user_for_reset(token):
    """The active user a reset token belongs to, if it's unused and not
    expired; else None (a made-up token looks the same as an old one)."""
    from datetime import datetime as _dt
    conn = get_connection()
    row = conn.execute(
        "SELECT u.* FROM password_resets r JOIN users u ON u.id = r.user_id "
        "WHERE r.token_hash = ? AND r.used_at IS NULL AND r.expires_at > ? AND u.active = 1",
        (_token_hash(token), _dt.utcnow().isoformat())).fetchone()
    conn.close()
    return dict(row) if row else None


def reset_password(token, new_password):
    """Set a new password through a reset link. Returns the user, or raises
    ValueError (the reason, for the page) when the link is no good or the
    password isn't allowed. Spends the link, cancels the user's other
    links, and ends every session they have (session_version)."""
    user = user_for_reset(token)
    if not user:
        raise ValueError("This link has expired or was already used.")
    problem = password_problem(new_password, user["email"])
    if problem:
        raise ValueError(problem)
    return _store_password(user, new_password)


def _store_password(user, new_password):
    """Save a new password (already checked), spend any reset links still
    open, and end every session from before (session_version)."""
    import bcrypt
    from datetime import datetime as _dt
    pw_hash = bcrypt.hashpw(new_password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    conn = get_connection()
    conn.execute("UPDATE users SET password_hash = ?, session_version = session_version + 1 "
                 "WHERE id = ?", (pw_hash, user["id"]))
    conn.execute("UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                 (_dt.utcnow().isoformat(), user["id"]))
    conn.commit()
    conn.close()
    return get_user_by_email(user["email"])


def change_password(email, current_password, new_password):
    """Change a signed-in user's password (the portal's Password page).
    The current password is asked for again, so a session left open on a
    shared computer can't be used to lock the owner out. Returns the user,
    or raises ValueError with the reason, for the page. Like a reset, it
    ends every session from before; the page keeps the one that asked."""
    user = verify_password(email, current_password or "")
    if not user:
        raise ValueError("The current password isn't right.")
    problem = password_problem(new_password, user["email"])
    if problem:
        raise ValueError(problem)
    if verify_password(email, new_password):
        raise ValueError("That's the password you have now. Choose a new one.")
    return _store_password(user, new_password)


def verify_password(email, password):
    """Return the user dict if credentials are valid, else None.

    Always runs a bcrypt check even when the user doesn't exist, so the
    response time doesn't reveal which emails are registered — a timing
    attack that's cheap to prevent and awkward to retrofit.
    """
    import bcrypt

    user = get_user_by_email(email)
    if not user:
        # Dummy hash to keep timing consistent.
        bcrypt.checkpw(b"dummy", bcrypt.hashpw(b"dummy", bcrypt.gensalt()))
        return None

    if bcrypt.checkpw(password.encode("utf-8"),
                      user["password_hash"].encode("utf-8")):
        return user
    return None

def get_documents(business_id):
    """Return this business's document sections in display order."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM documents WHERE business_id = ? ORDER BY position, id",
        (business_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _save_snapshot(conn, business_id):
    """Store the business's current sections as its published version."""
    import json as _json
    from datetime import datetime as _dt
    rows = conn.execute(
        "SELECT id, position, title, body FROM documents WHERE business_id = ? "
        "ORDER BY position, id", (business_id,)).fetchall()
    conn.execute(
        "INSERT INTO published_snapshot (business_id, sections, taken_at) "
        "VALUES (?, ?, ?) ON CONFLICT(business_id) DO UPDATE SET "
        "sections = excluded.sections, taken_at = excluded.taken_at",
        (business_id, _json.dumps([dict(r) for r in rows]),
         _dt.now().isoformat()))


def _snapshot_if_missing(conn, business_id):
    """Before the first edit of a clean business with no snapshot, keep what
    it has now: that IS what customers are being answered from."""
    has = conn.execute("SELECT 1 FROM published_snapshot WHERE business_id = ?",
                       (business_id,)).fetchone()
    if has:
        return
    row = conn.execute("SELECT documents_dirty FROM businesses WHERE id = ?",
                       (business_id,)).fetchone()
    if row is not None and not row["documents_dirty"]:
        _save_snapshot(conn, business_id)


def get_published_snapshot(business_id):
    """The sections as last published (list of dicts), or None."""
    import json as _json
    conn = get_connection()
    row = conn.execute("SELECT sections FROM published_snapshot WHERE business_id = ?",
                       (business_id,)).fetchone()
    conn.close()
    return _json.loads(row["sections"]) if row else None


def compare_to_snapshot(sections, snapshot):
    """What differs between the sections now and the published snapshot.

    Returns {"edited": ids whose title or body changed, "new": ids added
    since, "deleted": titles of published sections no longer here}. With no
    snapshot there's nothing to compare against, so nothing is reported
    rather than every section being called new.
    """
    result = {"edited": set(), "new": set(), "deleted": []}
    if snapshot is None:
        return result
    published = {s["id"]: s for s in snapshot}
    for s in sections:
        old = published.get(s["id"])
        if old is None:
            result["new"].add(s["id"])
        elif (same_text(old["title"], s["title"]) and
              same_text(old["body"], s["body"])):
            continue
        else:
            result["edited"].add(s["id"])
    here = {s["id"] for s in sections}
    result["deleted"] = [s["title"] for s in snapshot if s["id"] not in here]
    return result


def same_text(a, b):
    """Equal once line endings and surrounding whitespace are ignored: a
    browser sends a textarea with CRLF line endings, and the save strips."""
    def norm(t):
        return (t or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return norm(a) == norm(b)


def unpublished_changes(business):
    """compare_to_snapshot for a business row; nothing when it's clean."""
    if not business or not business["documents_dirty"]:
        return {"edited": set(), "new": set(), "deleted": []}
    return compare_to_snapshot(get_documents(business["id"]),
                               get_published_snapshot(business["id"]))


def save_upload_proposal(business_id, transcription, changes, created_by=None,
                         source="photo", hidden=(), origin=None):
    """Keep a photo's (or PDF's) proposed changes for review, replacing any
    earlier set. source: how it was read (photo_import.read_upload)."""
    import json as _json
    from datetime import datetime as _dt
    conn = get_connection()
    conn.execute(
        "INSERT INTO upload_proposals (business_id, created_at, created_by, "
        "transcription, changes, source, hidden, origin) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(business_id) DO UPDATE SET created_at = excluded.created_at, "
        "created_by = excluded.created_by, transcription = excluded.transcription, "
        "changes = excluded.changes, source = excluded.source, hidden = excluded.hidden, "
        "origin = excluded.origin",
        (business_id, _dt.now().isoformat(), created_by, transcription,
         _json.dumps(changes), source, _json.dumps(list(hidden or [])), origin))
    conn.commit()
    conn.close()


def get_upload_proposal(business_id):
    """{"transcription", "changes", "created_at", "created_by"} or None."""
    import json as _json
    conn = get_connection()
    row = conn.execute("SELECT * FROM upload_proposals WHERE business_id = ?",
                       (business_id,)).fetchone()
    conn.close()
    if not row:
        return None
    return {"transcription": row["transcription"],
            "changes": _json.loads(row["changes"]),
            "created_at": row["created_at"], "created_by": row["created_by"],
            "source": row["source"] or "photo",
            "hidden": _json.loads(row["hidden"]) if row["hidden"] else [],
            "origin": row["origin"]}


def delete_upload_proposal(business_id):
    conn = get_connection()
    conn.execute("DELETE FROM upload_proposals WHERE business_id = ?", (business_id,))
    conn.commit()
    conn.close()


# --- blocked time (the Calendar page; see booking_control.py) ---------------

def add_time_block(business_id, starts_at, ends_at, all_day=False, note=None,
                   created_by=None):
    from datetime import datetime as _dt
    conn = get_connection()
    cur = conn.execute(
        "INSERT INTO time_blocks (business_id, starts_at, ends_at, all_day, note, "
        "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (business_id, starts_at, ends_at, 1 if all_day else 0, note or None,
         created_by, _dt.now().isoformat()))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def list_time_blocks(business_id, ending_after=None):
    """One business's blocks, soonest first; with ending_after, only those
    that end after that "YYYY-MM-DD HH:MM"."""
    sql, args = "SELECT * FROM time_blocks WHERE business_id = ?", [business_id]
    if ending_after:
        sql += " AND ends_at > ?"
        args.append(ending_after)
    conn = get_connection()
    rows = conn.execute(sql + " ORDER BY starts_at, id", args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_time_block(business_id, block_id):
    """Remove one block. Scoped by business, so an id from someone else's
    business deletes nothing. Returns True if a row went."""
    conn = get_connection()
    cur = conn.execute("DELETE FROM time_blocks WHERE id = ? AND business_id = ?",
                       (block_id, business_id))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


# --- owner assistant (the Help page; see assistant.py) ---------------------

def _business_clause(business_id):
    return ("business_id IS NULL", []) if business_id is None else ("business_id = ?", [business_id])


def add_assistant_turn(*, business_id, user_email, role, content, handoff=None,
                       actions=None, created_at=None):
    import json as _json
    from datetime import datetime as _dt
    conn = get_connection()
    cur = conn.execute(
        "INSERT INTO assistant_turns (business_id, user_email, role, content, handoff, "
        "actions, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (business_id, user_email, role, content, handoff,
         _json.dumps(actions) if actions else None, created_at or _dt.now().isoformat()))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def recent_assistant_turns(*, business_id, user_email, limit=12):
    """The last `limit` turns for one person at one business, oldest first."""
    import json as _json
    where, args = _business_clause(business_id)
    conn = get_connection()
    rows = conn.execute(
        f"SELECT * FROM assistant_turns WHERE user_email = ? AND {where} "
        f"ORDER BY id DESC LIMIT ?", [user_email, *args, limit]).fetchall()
    conn.close()
    out = []
    for row in reversed(rows):
        d = dict(row)
        try:
            d["actions"] = _json.loads(d["actions"]) if d["actions"] else []
        except ValueError:
            d["actions"] = []
        out.append(d)
    return out


def clear_assistant_turns(*, business_id, user_email):
    where, args = _business_clause(business_id)
    conn = get_connection()
    conn.execute(f"DELETE FROM assistant_turns WHERE user_email = ? AND {where}",
                 [user_email, *args])
    conn.commit()
    conn.close()


# --- support requests (the Help page; see support.py) ----------------------

def add_support_request(*, business_id, business_name, user_email, contact,
                        is_demo, message, context, created_at=None):
    """File a request for help. Returns its id."""
    import json as _json
    from datetime import datetime as _dt
    conn = get_connection()
    cur = conn.execute(
        "INSERT INTO support_requests (business_id, business_name, user_email, "
        "contact, is_demo, message, context, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (business_id, business_name, user_email, contact, 1 if is_demo else 0,
         message, _json.dumps(context), created_at or _dt.now().isoformat()))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def _support_row(row):
    import json as _json
    out = dict(row)
    try:
        out["context"] = _json.loads(out["context"] or "{}")
    except ValueError:
        out["context"] = {}
    return out


def get_support_request(request_id):
    conn = get_connection()
    row = conn.execute("SELECT * FROM support_requests WHERE id = ?",
                       (request_id,)).fetchone()
    conn.close()
    return _support_row(row) if row else None


def list_support_requests(*, user_email=None, limit=200):
    """Newest first, open before resolved. With user_email, only that
    person's own (what the Help page shows them)."""
    conn = get_connection()
    sql, args = "SELECT * FROM support_requests", []
    if user_email is not None:
        sql += " WHERE user_email = ?"
        args.append(user_email)
    sql += " ORDER BY status = 'resolved', created_at DESC, id DESC LIMIT ?"
    args.append(limit)
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return [_support_row(r) for r in rows]


def count_open_support_requests():
    conn = get_connection()
    n = conn.execute("SELECT COUNT(*) FROM support_requests WHERE status = 'open'"
                     ).fetchone()[0]
    conn.close()
    return n


def resolve_support_request(request_id, resolved_by, reply=None):
    """Mark a request handled, with an optional note the sender will see."""
    from datetime import datetime as _dt
    conn = get_connection()
    cur = conn.execute(
        "UPDATE support_requests SET status = 'resolved', resolved_at = ?, "
        "resolved_by = ?, reply = ? WHERE id = ?",
        (_dt.now().isoformat(), resolved_by, (reply or "").strip() or None, request_id))
    conn.commit()
    conn.close()
    return cur.rowcount == 1


def reopen_support_request(request_id):
    conn = get_connection()
    cur = conn.execute(
        "UPDATE support_requests SET status = 'open', resolved_at = NULL, "
        "resolved_by = NULL WHERE id = ?", (request_id,))
    conn.commit()
    conn.close()
    return cur.rowcount == 1


def set_support_alert(request_id, alert):
    """How the operator was told ("emailed", "email not set up", "email failed: …")."""
    conn = get_connection()
    conn.execute("UPDATE support_requests SET alert = ? WHERE id = ?", (alert, request_id))
    conn.commit()
    conn.close()


def mark_documents_dirty(business_id):
    """Knowledge-base content changed somewhere other than a section (the
    menu): show "unpublished changes", keeping a snapshot to discard back to."""
    conn = get_connection()
    _snapshot_if_missing(conn, business_id)
    conn.execute("UPDATE businesses SET documents_dirty = 1 WHERE id = ?",
                 (business_id,))
    conn.commit()
    conn.close()


def discard_document_changes(business_id, updated_by=None):
    """Put the sections back as they were last published. Returns False if
    there's no published version to go back to.

    Edits being discarded aren't lost: a changed section is restored through
    the same path as a save, so its unpublished wording goes into
    document_versions (the section's History). A section added since is
    deleted; one deleted since comes back (as a new row).
    """
    snapshot = get_published_snapshot(business_id)
    if snapshot is None:
        return False
    current = {s["id"]: s for s in get_documents(business_id)}
    kept = set()
    for s in snapshot:
        now = current.get(s["id"])
        if now is None:
            add_document_section(business_id, s["title"], s["body"],
                                 position=s["position"], updated_by=updated_by)
            continue
        kept.add(s["id"])
        if (now["title"], now["body"]) != (s["title"], s["body"]):
            update_document_section(s["id"], s["title"], s["body"],
                                    updated_by=updated_by)
        if now["position"] != s["position"]:
            conn = get_connection()
            conn.execute("UPDATE documents SET position = ? WHERE id = ?",
                         (s["position"], s["id"]))
            conn.commit()
            conn.close()
    for sid in current:
        if sid not in kept:
            delete_document_section(sid)
    # Back to exactly what customers are answered from: clean, and the
    # snapshot refreshed so re-added sections carry their new ids.
    set_documents_clean(business_id)
    return True


def add_document_section(business_id, title, body, position=None,
                         updated_by=None):
    """Add a section. Appends to the end unless a position is given."""
    from datetime import datetime as _dt
    conn = get_connection()
    _snapshot_if_missing(conn, business_id)
    if position is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM documents "
            "WHERE business_id = ?", (business_id,)
        ).fetchone()
        position = row["p"]
    cursor = conn.execute(
        """
        INSERT INTO documents (business_id, position, title, body,
                               updated_at, updated_by)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (business_id, position, title, body, _dt.now().isoformat(), updated_by)
    )
    doc_id = cursor.lastrowid
    conn.execute("UPDATE businesses SET documents_dirty = 1 WHERE id = ?",
                 (business_id,))
    conn.commit()
    conn.close()
    return doc_id


def update_document_section(document_id, title, body, updated_by=None):
    """Update a section, keeping the previous content as a version."""
    from datetime import datetime as _dt
    conn = get_connection()

    old = conn.execute("SELECT * FROM documents WHERE id = ?",
                       (document_id,)).fetchone()
    if not old:
        conn.close()
        return
    _snapshot_if_missing(conn, old["business_id"])

    conn.execute(
        """
        INSERT INTO document_versions (document_id, title, body, saved_at, saved_by)
        VALUES (?, ?, ?, ?, ?)
        """,
        (document_id, old["title"], old["body"], old["updated_at"],
         old["updated_by"])
    )
    conn.execute(
        "UPDATE documents SET title = ?, body = ?, updated_at = ?, updated_by = ? "
        "WHERE id = ?",
        (title, body, _dt.now().isoformat(), updated_by, document_id)
    )
    conn.execute("UPDATE businesses SET documents_dirty = 1 WHERE id = ?",
                 (old["business_id"],))
    conn.commit()
    conn.close()


def delete_document_section(document_id):
    """Remove a section. Versions are kept — they reference the id only."""
    conn = get_connection()
    row = conn.execute("SELECT business_id FROM documents WHERE id = ?",
                       (document_id,)).fetchone()
    if not row:
        conn.close()
        return
    _snapshot_if_missing(conn, row["business_id"])
    conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
    conn.execute("UPDATE businesses SET documents_dirty = 1 WHERE id = ?",
                 (row["business_id"],))
    conn.commit()
    conn.close()


def get_document_versions(document_id, limit=10):
    """Return recent previous versions of a section, newest first."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM document_versions WHERE document_id = ? "
        "ORDER BY id DESC LIMIT ?",
        (document_id, limit)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_documents_clean(business_id):
    """Clear the dirty flag after a successful re-ingest, and keep the
    sections as the published version ("Discard changes" restores them)."""
    conn = get_connection()
    conn.execute("UPDATE businesses SET documents_dirty = 0 WHERE id = ?",
                 (business_id,))
    _save_snapshot(conn, business_id)
    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# Geocode cache
# ---------------------------------------------------------------------------

def get_cached_geocode(query):
    """Return {'result': <dict or None>} if this query was looked up before.

    The wrapper dict distinguishes "never asked" (None) from "asked, and the
    answer was no match" ({'result': None}) — without it, every remembered
    miss would be looked up again forever.
    """
    import json as _json
    conn = get_connection()
    row = conn.execute(
        "SELECT result FROM geocode_cache WHERE query = ?", (query,)
    ).fetchone()
    conn.close()
    if row is None:
        return None
    if not row["result"]:
        return {"result": None, "detail": None}
    stored = _json.loads(row["result"])
    # Rows written before the detail was cached hold the bare result dict.
    if isinstance(stored, dict) and "result" in stored:
        return stored
    return {"result": stored, "detail": None}


def save_cached_geocode(query, result, detail=None):
    """Remember a lookup, hit or miss, along with why it missed."""
    import json as _json
    from datetime import datetime
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO geocode_cache (query, result, fetched_at)
        VALUES (?, ?, ?)
        ON CONFLICT(query) DO UPDATE SET
            result = excluded.result, fetched_at = excluded.fetched_at
        """,
        (query, _json.dumps({"result": result, "detail": detail}),
         datetime.now().isoformat())
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Geocode usage
# ---------------------------------------------------------------------------

def reserve_geocode_call(usage_key, day):
    """Count one geocoding call against a business's day, returning the new total.

    Increment-then-check rather than check-then-increment: the UPSERT is a
    single atomic statement, so two gunicorn workers can't both read "99"
    and both decide they're clear. The cost of that ordering is that
    attempts made after the limit is reached still increment, so the number
    can exceed the limit — it becomes a count of attempts rather than of
    calls. That's the more useful number anyway when someone is hammering
    the endpoint.
    """
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO geocode_usage (usage_key, day, calls)
        VALUES (?, ?, 1)
        ON CONFLICT(usage_key, day) DO UPDATE SET calls = calls + 1
        """,
        (usage_key, day)
    )
    # Read back on the SAME connection before committing. The INSERT already
    # took SQLite's write lock, so no other worker can slip between these two
    # statements — the same guarantee RETURNING would give, without depending
    # on the SQLite version that happens to be bundled wherever this runs.
    row = conn.execute(
        "SELECT calls FROM geocode_usage WHERE usage_key = ? AND day = ?",
        (usage_key, day)
    ).fetchone()
    conn.commit()
    conn.close()
    return row["calls"]


def get_geocode_usage(usage_key, day):
    """Calls already counted for this business today."""
    conn = get_connection()
    row = conn.execute(
        "SELECT calls FROM geocode_usage WHERE usage_key = ? AND day = ?",
        (usage_key, day)
    ).fetchone()
    conn.close()
    return row["calls"] if row else 0


def add_model_spend(spend_key, day, micro_dollars):
    """Add one model call's cost (millionths of a dollar) to a key's day.
    One atomic UPSERT, so threads and workers can't lose each other's adds."""
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO model_spend (spend_key, day, micro_dollars)
        VALUES (?, ?, ?)
        ON CONFLICT(spend_key, day) DO UPDATE SET
            micro_dollars = micro_dollars + excluded.micro_dollars
        """,
        (spend_key, day, int(micro_dollars))
    )
    conn.commit()
    conn.close()


def get_model_spend(spend_key, day):
    """Millionths of a dollar already spent under this key today."""
    conn = get_connection()
    row = conn.execute(
        "SELECT micro_dollars FROM model_spend WHERE spend_key = ? AND day = ?",
        (spend_key, day)
    ).fetchone()
    conn.close()
    return row["micro_dollars"] if row else 0


_LEDGER_COLUMNS = ("business_id", "month", "created_at", "purpose", "label",
                   "billable", "model", "input_tokens", "output_tokens",
                   "cache_read_tokens", "cache_write_tokens", "micro_dollars")


def add_usage(**row):
    """One model call in the ledger (usage.record). Returns the row's id."""
    conn = get_connection()
    cur = conn.execute(
        f"INSERT INTO usage_ledger ({', '.join(_LEDGER_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(_LEDGER_COLUMNS))})",
        tuple(row.get(c) for c in _LEDGER_COLUMNS))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def month_spend(business_id, month):
    """Millionths of a dollar a business's billable calls cost this month."""
    conn = get_connection()
    row = conn.execute(
        "SELECT COALESCE(SUM(micro_dollars), 0) AS spent FROM usage_ledger "
        "WHERE business_id = ? AND month = ? AND billable = 1",
        (business_id, month)).fetchone()
    conn.close()
    return row["spent"]


def month_spend_by_business(month):
    """{business_id: micro-dollars} of billable calls for one month."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT business_id, SUM(micro_dollars) AS spent FROM usage_ledger "
        "WHERE month = ? AND billable = 1 GROUP BY business_id", (month,)).fetchall()
    conn.close()
    return {r["business_id"]: r["spent"] for r in rows}


def usage_rows(after_id=0, business_id=None):
    """Ledger rows newer than an id, oldest first (journey_eval's costs)."""
    conn = get_connection()
    sql, args = "SELECT * FROM usage_ledger WHERE id > ?", [after_id]
    if business_id is not None:
        sql += " AND business_id = ?"
        args.append(business_id)
    rows = conn.execute(sql + " ORDER BY id", args).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def last_usage_id():
    conn = get_connection()
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS id FROM usage_ledger").fetchone()
    conn.close()
    return row["id"]


def claim_usage_alert(business_id, period, kind):
    """True the first time (business, period, kind) is claimed, False after.
    One INSERT OR IGNORE, so two threads crossing the line together send
    one alert, not two."""
    from datetime import datetime as _dt
    conn = get_connection()
    cur = conn.execute(
        "INSERT OR IGNORE INTO usage_alerts (business_id, period, kind, created_at) "
        "VALUES (?, ?, ?, ?)", (business_id, period, kind, _dt.now().isoformat()))
    conn.commit()
    conn.close()
    return cur.rowcount == 1


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------
#
# Everything below deletes personal data that has stopped being useful.
#
# What's kept and why, because "how long do you keep my details?" is a
# question a real client will ask and "forever, we never thought about it"
# is not an answer:
#
#   messages            90 days. Long enough to review how the assistant is
#                       answering and to settle a dispute about what was
#                       said; short enough that a year of strangers' phone
#                       numbers and problems isn't sitting in a file on a
#                       hosted disk.
#   conversation_state  7 days. It's the half-finished booking someone
#                       abandoned — working state, not a record. It also
#                       holds the address under _checks.
#   geocode_cache       30 days. Keyed BY the address, so it is a list of
#                       every place a customer has asked to be visited. The
#                       cache exists to avoid paying twice for the same
#                       lookup in the same week, not to build that list.
#
# Appointments are deliberately NOT pruned. They're the business's own
# records — an owner looking up what they did for a customer last spring is
# the normal case, and deleting that to satisfy a tidiness impulse would be
# destroying their books. When a real retention policy is needed it belongs
# there as a per-business setting, not as a default this code picks.

MESSAGE_RETENTION_DAYS = int(os.environ.get("MESSAGE_RETENTION_DAYS", "90"))
STATE_RETENTION_DAYS   = int(os.environ.get("STATE_RETENTION_DAYS", "7"))
GEOCODE_RETENTION_DAYS = int(os.environ.get("GEOCODE_RETENTION_DAYS", "30"))
# Resolved support requests: long enough to spot a problem that keeps coming
# back, not forever. Open ones are never pruned; someone still owes a reply.
SUPPORT_RETENTION_DAYS = int(os.environ.get("SUPPORT_RETENTION_DAYS", "180"))
# Owner-assistant conversations: how-to chat, useful for a few weeks at most.
ASSISTANT_RETENTION_DAYS = int(os.environ.get("ASSISTANT_RETENTION_DAYS", "30"))


def _cutoff(days):
    """An ISO timestamp `days` in the past — the format these columns use."""
    from datetime import datetime as _dt, timedelta as _td
    return (_dt.now() - _td(days=days)).isoformat()


def prune_personal_data(now=None):
    """Delete personal data past its retention window. Returns the counts.

    Opportunistic, like the rate-limit prune and calendar reconciliation:
    there's no scheduler here, and a late prune costs a few extra days of
    retention rather than anything worse.

    Returns a dict so the caller can say what it did. Silent housekeeping
    is housekeeping nobody can tell has stopped — that's now happened twice
    in this codebase.
    """
    conn = get_connection()
    removed = {}
    try:
        cur = conn.execute("DELETE FROM messages WHERE timestamp < ?",
                           (_cutoff(MESSAGE_RETENTION_DAYS),))
        removed["messages"] = cur.rowcount

        cur = conn.execute("DELETE FROM conversation_state WHERE last_updated < ?",
                           (_cutoff(STATE_RETENTION_DAYS),))
        removed["conversation_state"] = cur.rowcount

        # Notices quote the customer's name and appointment; they go with the
        # conversation log they were copied into.
        cur = conn.execute("DELETE FROM notifications WHERE created_at < ?",
                           (_cutoff(MESSAGE_RETENTION_DAYS),))
        removed["notifications"] = cur.rowcount

        cur = conn.execute("DELETE FROM geocode_cache WHERE fetched_at < ?",
                           (_cutoff(GEOCODE_RETENTION_DAYS),))
        removed["geocode_cache"] = cur.rowcount

        cur = conn.execute("DELETE FROM support_requests WHERE status = 'resolved' "
                           "AND resolved_at < ?", (_cutoff(SUPPORT_RETENTION_DAYS),))
        removed["support_requests"] = cur.rowcount

        cur = conn.execute("DELETE FROM assistant_turns WHERE created_at < ?",
                           (_cutoff(ASSISTANT_RETENTION_DAYS),))
        removed["assistant_turns"] = cur.rowcount

        conn.commit()
    finally:
        conn.close()

    if any(removed.values()):
        log.info("Retention: removed %s",
                 ", ".join(f"{v} {k}" for k, v in removed.items() if v))
    return removed


def prune_rate_limits(older_than_seconds=172800):
    """Drop counters from closed windows. Returns how many rows went.

    Returning the count rather than nothing so the caller can say whether it
    did anything — housekeeping that runs silently is housekeeping nobody
    can tell has stopped running.
    """
    import time
    conn = get_connection()
    cursor = conn.execute("DELETE FROM rate_limits WHERE window_start < ?",
                          (int(time.time()) - older_than_seconds,))
    removed = cursor.rowcount
    conn.commit()
    conn.close()
    return removed


# ---------------------------------------------------------------------------
# Billing (billing.py)
# ---------------------------------------------------------------------------

# Columns only Stripe's webhook writes. A name not on this list can't be
# set through update_billing_from_stripe: the column names go into SQL.
_STRIPE_FIELDS = {
    "stripe_customer", "stripe_subscription", "status", "trial_end",
    "period_end", "cancel_at_period_end", "cancel_at", "livemode", "stripe_synced_at",
    "last_payment", "last_payment_at", "last_payment_cents",
}


def get_billing(business_id):
    """The business's billing row as a dict, or None if nothing is set."""
    conn = get_connection()
    row = conn.execute("SELECT * FROM billing WHERE business_id = ?",
                       (business_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def all_billing():
    """{business_id: billing row} for every business that has one."""
    conn = get_connection()
    rows = conn.execute("SELECT * FROM billing").fetchall()
    conn.close()
    return {row["business_id"]: dict(row) for row in rows}


def set_billing_terms(business_id, price_cents, first_bill_on, note, updated_by):
    """The operator's terms for one business: price (cents a month, or None
    for not set), the first bill's date (YYYY-MM-DD; before it is free, None
    for billed at sign-up) and a note."""
    conn = get_connection()
    conn.execute("""
        INSERT INTO billing (business_id, price_cents, first_bill_on, note,
                             updated_at, updated_by)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(business_id) DO UPDATE SET
            price_cents = excluded.price_cents,
            first_bill_on = excluded.first_bill_on,
            note        = excluded.note,
            updated_at  = excluded.updated_at,
            updated_by  = excluded.updated_by
    """, (business_id, price_cents, first_bill_on, note,
          datetime.utcnow().isoformat(timespec="seconds"), updated_by))
    conn.commit()
    conn.close()


def update_billing_from_stripe(business_id, **fields):
    """Record what Stripe said about a business's subscription or payment."""
    unknown = set(fields) - _STRIPE_FIELDS
    if unknown:
        raise ValueError(f"not a Stripe billing field: {sorted(unknown)}")
    if not fields:
        return
    conn = get_connection()
    conn.execute("INSERT OR IGNORE INTO billing (business_id) VALUES (?)",
                 (business_id,))
    assignments = ", ".join(f"{name} = ?" for name in fields)
    conn.execute(f"UPDATE billing SET {assignments} WHERE business_id = ?",
                 (*fields.values(), business_id))
    conn.commit()
    conn.close()


def business_for_stripe_customer(customer_id):
    """The business whose Stripe customer this is, or None."""
    if not customer_id:
        return None
    conn = get_connection()
    row = conn.execute("SELECT business_id FROM billing WHERE stripe_customer = ?",
                       (customer_id,)).fetchone()
    conn.close()
    return row["business_id"] if row else None


def stripe_event_seen(event_id):
    conn = get_connection()
    row = conn.execute("SELECT 1 FROM stripe_events WHERE id = ?",
                       (event_id,)).fetchone()
    conn.close()
    return row is not None


def record_stripe_event(event_id, event_type, business_id=None):
    """Note that an event was handled (after it was, so a failure is retried)."""
    conn = get_connection()
    conn.execute("INSERT OR IGNORE INTO stripe_events (id, type, business_id, received_at) "
                 "VALUES (?, ?, ?, ?)",
                 (event_id, event_type, business_id,
                  datetime.utcnow().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()
