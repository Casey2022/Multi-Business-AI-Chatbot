# config.py — YAML configuration loader.
#
# No global CONFIG — configs load per-request so one server can serve
# many businesses from different YAML files simultaneously.
# app.py calls load_config() at the start of every request and passes
# the result through to every function that needs it.

import re
import yaml
from pathlib import Path

import logging
log = logging.getLogger("config")


# Fields an owner may edit. Anything not listed is operator-only —
# guardrails, keyword rules, booking templates, and calendar config all
# stay out of reach because breaking them has consequences an owner has
# no way to anticipate.
EDITABLE_FIELDS = {
    "business.name":        {"label": "Business name",   "type": "text"},
    "business.phone":       {"label": "Phone",           "type": "text"},
    # A separate after-hours line (Bob's on-call dispatcher). Emergencies
    # outside hours go here; everything else to the phone above.
    "business.emergency_phone": {"label": "After-hours emergency line (if you have one)",
                                 "type": "text"},
    "business.address":     {"label": "Address",         "type": "text"},
    # The weekly hours: bookings follow them, and the hours customers are
    # told ("Tue-Sun, 7am-3pm") are made from them (scheduling.hours_text).
    # Before 2026-10-23 that text was a field of its own, and an owner who
    # edited it told customers one thing while bookings followed another.
    "calendar.scheduling.business_hours": {"label": "Opening hours",
                                           "type": "hours"},
    "business.service_area":{"label": "Service area",    "type": "text"},
    # Rows with a fixed key each (services.py): a rename keeps every link
    # (notice, length, questions, cancellation rules) pointing at it.
    "services":             {"label": "Services offered","type": "services"},
    "booking.noun":         {"label": "What you call a booking",
                             "type": "text"},
    "bot.persona_preset":   {"label": "Bot personality", "type": "choice"},

    # Service area. Two plain controls rather than one clever one: an on/off
    # an owner can see at a glance, and a distance picked from a list so
    # there's no such thing as an invalid answer. The booking flow asks for
    # an address by itself when this is on — the owner never has to know
    # that's how it works.
    "business.service_radius.enabled": {
        "label": "Limit service area?",
        "type": "select",
        "coerce": "bool",
        "options": {
            "no":  "No — take bookings anywhere",
            "yes": "Yes — check the customer's address first",
        },
    },
    "business.service_radius.miles": {
        "label": "How far will you travel?",
        "type": "select",
        "coerce": "int",
        "options": {str(m): f"{m} miles" for m in
                    (5, 10, 15, 20, 25, 30, 40, 50)},
    },
    "booking.extra_questions": {"label": "Extra booking questions",
                                "type": "questions"},

    # Pausing new bookings (booking_control.py). Never set means taking
    # bookings. The message and the date only matter while it's "no"; the
    # Settings page shows them then, and saving "yes" clears the date.
    "booking.accepting": {
        "label": "Taking new bookings?",
        "type": "select",
        "coerce": "bool",
        "options": {
            "yes": "Yes — the assistant takes bookings",
            "no":  "No — pause new bookings",
        },
    },
    "booking.paused_message": {"label": "What the assistant says instead",
                               "type": "long_text"},
    "booking.resume_on": {"label": "Turn bookings back on automatically on",
                          "type": "date"},

    # Who hears about a new booking (booking_email.py). Empty: nobody.
    "booking.notify_email": {"label": "Email new bookings to", "type": "emails"},

    # Whether the business has a Menu page at all. Off for a business that
    # quotes per job (a plumber, a contractor). The Settings page won't let
    # it go off while the menu still has items, so prices never vanish by
    # surprise; see menu.enabled for what "never set" means.
    "menu_enabled": {
        "label": "Keep a price list?",
        "type": "select",
        "coerce": "bool",
        "options": {
            "yes": "Yes — keep a Prices page of items and prices",
            "no":  "No — we quote per job (no Prices page)",
        },
    },
}


# Guardrails for owner-authored booking questions.
#
# The booking flow fills "service" and "datetime" itself, and stashes the
# parsed timestamp under "datetime_parsed". A question whose key collided
# with one of those would quietly overwrite a real slot, so those names are
# off limits. The cap keeps a booking conversation from turning into a
# ten-question interrogation.
MAX_EXTRA_QUESTIONS = 5
RESERVED_SLOT_KEYS  = {"service", "datetime", "datetime_parsed"}




def slugify(label):
    """Turn an owner-facing label into a storage key.

    'Service address' -> 'service_address'. The key is what gets stored in
    the appointment's details JSON and what the admin humanizes back into a
    row label, so it has to be lowercase, underscore-separated, and free of
    anything that would look wrong in JSON.
    """
    return re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")


def coerce_choice(raw, spec):
    """Turn a posted dropdown value into the type the config stores.

    Every form value arrives as a string. Storing "20" where the YAML says
    20 would make the two compare unequal forever, so the override would
    never clear and the business would stop inheriting the file.
    """
    kind = spec.get("coerce")
    if kind == "int":
        return int(raw)
    if kind == "bool":
        return raw == "yes"
    return raw


def choice_value(config, field, spec):
    """The dropdown value that matches what's currently stored."""
    current = get_nested(config, field)
    if spec.get("coerce") == "bool":
        return "yes" if current else "no"
    return str(current) if current is not None else None


def humanize(key):
    """Fallback display label for a question key: 'service_address' -> 'Service address'."""
    return key.replace("_", " ").strip().capitalize()


def question_label(question):
    """The owner-facing label for one extra question.

    A label is only stored when it differs from what the key humanizes to,
    so configs written by hand in YAML (key + prompt, no label) still get a
    sensible label without anyone having to type one.
    """
    return (question.get("label") or "").strip() or humanize(question["key"])


def question_labels(config):
    """Map each configured question key to its owner-facing label.

    One place decides how a stored answer is named to a human. The
    customer's confirmation message, the calendar event description, and
    the admin all read from here, so a label corrected in settings shows up
    everywhere that answer appears rather than in one of the three.
    """
    questions = (config.get("booking") or {}).get("extra_questions") or []
    return {q["key"]: question_label(q) for q in questions}


def question_prompts(config):
    """Map each configured question key to the words the customer was asked.

    The companion to question_labels. A label names an answer; a prompt is
    the question that produced it, and for a bare yes or no the question is
    the only thing that makes the answer mean anything.
    """
    questions = (config.get("booking") or {}).get("extra_questions") or []
    return {q["key"]: (q.get("prompt") or "").strip() for q in questions}


def question_only(prompt):
    """A prompt with its trailing aside removed, for reading back mid-sentence.

    Owners write the how-to-answer part in brackets -- "(yes/no - it helps us
    allow the right time)" -- which is useful when asking and clutter when
    quoting the question back inside a confirmation.
    """
    import re
    return re.sub(r"\s*\([^()]*\)\s*$", "", (prompt or "").strip()).strip()


def extra_question_rows(config):
    """Build the settings editor's rows: every saved question, padded to the cap.

    The form always posts MAX_EXTRA_QUESTIONS rows, so the cap is visible on
    the page instead of being a rule the owner discovers by breaking it.
    """
    questions = (config.get("booking") or {}).get("extra_questions") or []
    rows = []
    for index in range(MAX_EXTRA_QUESTIONS):
        question = questions[index] if index < len(questions) else None
        rows.append({
            "number": index + 1,
            "index":  index,
            "key":    question["key"] if question else "",
            "label":  question_label(question) if question else "",
            "prompt": (question.get("prompt") or "") if question else "",
            # Empty means "every service", which is how the editor shows an
            # unconditional question: nothing ticked.
            "services": list((question.get("services") or []) if question else []),
        })
    return rows


def parse_extra_questions(form, field="booking.extra_questions",
                          offered_services=None):
    """Read the settings editor's rows back into a booking.extra_questions list.

    Each row posts three inputs — 'field[i].label', 'field[i].prompt', and a
    hidden 'field[i].key'. The hidden key is what makes a rename safe: it is
    minted once, from the label, the first time a row is filled in, and then
    carried on every save afterwards. Editing the label of an existing row
    therefore relabels its past answers instead of orphaning them under a
    key nobody asks for anymore.

    A row may also post 'field[i].services' any number of times, once per
    ticked service. None ticked means the question applies to every booking,
    which is both the default and what every question meant before
    conditions existed.

    Returns (questions, errors); when errors is non-empty the caller should
    reject the whole field rather than save a partly-understood list.
    """
    # The catalogue the checkboxes were drawn from. A posted service that
    # isn't in it means the page was built before a service was renamed --
    # saving it would store a condition that can never match, and the owner
    # would never be asked the question again with nothing to explain why.
    catalogue = {" ".join(str(s).lower().split()): s
                 for s in (offered_services or []) if s}
    # If the form carries no question rows at all, it isn't the questions
    # editor — say so with None rather than reading "no rows" as "delete
    # every question this business has".
    if not any(f"{field}[{index}].prompt" in form
               for index in range(MAX_EXTRA_QUESTIONS)):
        return None, []

    questions = []
    errors    = []
    seen      = set()

    for index in range(MAX_EXTRA_QUESTIONS):
        row    = index + 1
        label  = (form.get(f"{field}[{index}].label")  or "").strip()
        prompt = (form.get(f"{field}[{index}].prompt") or "").strip()
        posted = (form.get(f"{field}[{index}].key")    or "").strip()

        if not label and not prompt:
            continue                    # an empty row is simply no question

        if not label or not prompt:
            errors.append(f"Row {row}: fill in both the label and the "
                          f"question, or clear them both.")
            continue

        # Trust the hidden key only if it still looks like one we minted;
        # it arrives from the browser like any other form value.
        key = posted if posted and posted == slugify(posted) else slugify(label)

        if not key:
            errors.append(f"Row {row}: '{label}' doesn't contain any letters "
                          f"or numbers to build a name from.")
            continue
        if key in RESERVED_SLOT_KEYS:
            errors.append(f"Row {row}: '{label}' is reserved — the booking "
                          f"flow already collects that.")
            continue
        if key in seen:
            errors.append(f"Row {row}: '{label}' repeats an earlier question.")
            continue

        picked, unknown = [], []
        for name in form.getlist(f"{field}[{index}].services"):
            match = catalogue.get(" ".join(str(name).lower().split()))
            if match:
                picked.append(match)
            elif catalogue:
                unknown.append(name)
        if unknown:
            errors.append(f"Row {row}: '{label}' is set for "
                          f"{', '.join(repr(u) for u in unknown)}, which this "
                          f"business doesn't offer any more. Reload the page "
                          f"and pick again.")
            continue

        seen.add(key)
        question = {"key": key, "prompt": prompt}
        # Only write the key when there's a condition: a question that
        # applies to everything should stay byte-identical to the YAML, so
        # the override clears and the business keeps inheriting the file.
        if picked:
            question["services"] = picked
        # Store the label only when the key can't produce it. Keeps a config
        # that matches its YAML byte-identical, so the override gets cleared
        # and the business goes back to inheriting from the file.
        if label != humanize(key):
            question["label"] = label
        questions.append(question)

    return questions, errors


_TIME = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                 "Saturday", "Sunday")


def parse_weekly_hours(form, field="calendar.scheduling.business_hours"):
    """Read the Settings hours table back into {"0": ["HH:MM", "HH:MM"], ...}.

    Each day posts 'field[d].open' (a tick), 'field[d].from' and
    'field[d].to'. An unticked day is closed. Returns (table, errors), or
    (None, []) when the form doesn't carry the table at all."""
    if f"{field}.posted" not in form:
        return None, []
    table, errors = {}, []
    for day, name in enumerate(WEEKDAY_NAMES):
        if not form.get(f"{field}[{day}].open"):
            continue
        start = (form.get(f"{field}[{day}].from") or "").strip()
        end = (form.get(f"{field}[{day}].to") or "").strip()
        a, b = _TIME.fullmatch(start), _TIME.fullmatch(end)
        if not a or not b:
            errors.append(f"{name}: give an opening and a closing time")
            continue
        start = f"{int(a.group(1)):02d}:{a.group(2)}"
        end = f"{int(b.group(1)):02d}:{b.group(2)}"
        if end <= start:
            errors.append(f"{name}: closing time has to be after opening time")
            continue
        table[str(day)] = [start, end]
    if not table and not errors:
        errors.append("Open at least one day: with none, nothing can be booked")
    return table, errors


def _set_nested(config, dotted_field, value):
    """Set a dotted path into a nested dict: 'business.phone' → config['business']['phone']."""
    parts = dotted_field.split(".")
    target = config
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = value


# Shared files in config/, not businesses: the persona presets and what
# every business is told (defaults.yaml, 2026-10-23).
SHARED_FILES = {"personas.yaml", "defaults.yaml"}


def business_config_paths(folder="config"):
    """Every business's YAML, sorted; never a shared file."""
    return sorted(p for p in Path(folder).glob("*.yaml") if p.name not in SHARED_FILES)


def _with_defaults(config):
    """config/defaults.yaml under the business's own settings, and the
    universal guardrails assembled: each "- rule: name" item is that shared
    rule with its blanks filled from bot.words, each text item the
    business's own, joined in order. The prompt is byte-identical to the
    single block each business used to carry (defaults_test.py)."""
    path = Path(__file__).resolve().parent / "config" / "defaults.yaml"
    defaults = yaml.safe_load(path.read_text()) if path.exists() else {}
    shared = (defaults.get("bot") or {})
    bot = config.setdefault("bot", {})
    guardrails = bot.get("guardrails")
    if isinstance(guardrails, dict) or guardrails is None:
        guardrails = bot.setdefault("guardrails", {})
        for channel, text in (shared.get("guardrails") or {}).items():
            guardrails.setdefault(channel, text)
        universal = guardrails.get("universal")
        if isinstance(universal, list):
            words = {str(k): str(v) for k, v in (bot.get("words") or {}).items()}

            class _Blank(dict):
                def __missing__(self, key):
                    return "{" + key + "}"     # {phone} and friends: filled later
            rules = shared.get("guardrail_rules") or {}
            parts = []
            for item in universal:
                if isinstance(item, dict) and "rule" in item:
                    parts.append(rules[item["rule"]].format_map(_Blank(words)))
                else:
                    parts.append(str(item))
            guardrails["universal"] = "".join(parts)
    return config


def load_personas():
    """Load the shared persona presets."""
    with open("config/personas.yaml", "r") as f:
        return yaml.safe_load(f) or {}


class ConfigUnreadable(Exception):
    """A business's config couldn't be loaded, whatever the reason (a YAML
    error, a section in the wrong shape). One exception to catch: the
    owner's portal shows a page saying so (admin/routes.py) instead of a
    general 500, and config_check.py says what's wrong in words."""

    def __init__(self, path, cause):
        super().__init__(f"{path}: {type(cause).__name__}: {cause}")
        self.path, self.cause = str(path), cause


def phone_without_loading(business):
    """The business's phone when its config can't be loaded: the owner's
    saved number, else the one in the YAML, else None. For saying "call us"
    while the rest is broken (the customer fallback, the portal's page)."""
    phone = None
    try:
        from db import get_config_overrides
        phone = get_config_overrides(business["id"]).get("business.phone")
    except Exception:
        pass
    if not phone:
        try:
            raw = yaml.safe_load(Path(business["config_path"]).read_text())
            phone = ((raw or {}).get("business") or {}).get("phone")
        except Exception:
            pass
    return phone.strip() if isinstance(phone, str) and phone.strip() else None


def load_config(config_path, business_id=None):
    """Load a business config: YAML as the base, database overrides on top.

    YAML is the initial state from onboarding; the config_overrides table is
    the current state after any owner edits. Overrides win.

    business_id is optional so scripts that only need the file (ingestion,
    seeding) can skip the database entirely.

    Any failure is a ConfigUnreadable, with the original as its cause.
    """
    try:
        return _load_config(config_path, business_id)
    except Exception as e:
        raise ConfigUnreadable(config_path, e) from e


def _load_config(config_path, business_id=None):
    path = Path(config_path)
    with open(path, "r") as f:
        config = yaml.safe_load(f)
    _with_defaults(config)

    if business_id is not None:
        from db import get_config_overrides
        for field, value in get_config_overrides(business_id).items():
            if field in EDITABLE_FIELDS:      # ignore anything stale or unexpected
                _set_nested(config, field, value)
            elif field == "menu" and isinstance(value, list):
                # The published menu, when it has been changed from the YAML
                # (menu.publish_draft). Not on the Settings form, so not in
                # EDITABLE_FIELDS; "menu_draft" is deliberately ignored here:
                # customers see a menu change only once it's published.
                config["menu"] = value
            elif field == "cancellation":
                # The owner's published cancellation rules (policy_form;
                # "cancellation_draft" is ignored here the same way).
                import policy_form
                policy_form.apply_live(config, value)
            elif field == "notice":
                # The owner's published booking notice (notice_form;
                # "notice_draft" is ignored here the same way).
                import notice_form
                notice_form.apply_live(config, value)
            elif field == "website" and isinstance(value, dict):
                # The chat on the client's own website (site_chat.py), from
                # its own page. Live at once: it isn't something the
                # assistant says.
                config["website"] = value
            elif field == "holidays" and isinstance(value, list):
                # The holidays the owner closes for (Calendar page). Live at
                # once, like the page's blocks; the YAML's list is the default.
                config.setdefault("calendar", {})["holidays"] = value

        # The owner's blocked time (Calendar page), read by scheduling.py
        # beside the weekly blackout. Only blocks that haven't ended: past
        # ones can't affect a booking, and the list stays short.
        try:
            from db import list_time_blocks
            from datetime import datetime as _dt, timedelta as _td
            since = (_dt.now() - _td(days=1)).strftime("%Y-%m-%d %H:%M")
            blocks = [{"start": b["starts_at"], "end": b["ends_at"]}
                      for b in list_time_blocks(business_id, ending_after=since)]
        except Exception:
            blocks = []
        # And the holidays they close for, as all-day blocks (holidays.py):
        # the same list, so nothing downstream needs to know the difference.
        import clock
        import holidays
        blocks += holidays.blocks(holidays.ticked(config), clock.utc_now().year)
        config.setdefault("calendar", {}).setdefault("scheduling", {})["blocks"] = blocks

        # Stamp the business's immutable slug onto the config, AFTER the
        # overrides so nothing an owner types can reach it. Anything that
        # needs a stable per-business identifier — the vector collection
        # above all — reads this rather than re-deriving one from the
        # business name, which is an editable display string.
        from db import get_business_by_id
        row = get_business_by_id(business_id)
        if row:
            config.setdefault("business", {})["slug"] = row["slug"]
            # The id too: the simulated calendar reads busy time straight out
            # of the appointments table and must scope that to one business.
            # Without this its filter is None, and every business sees every
            # other business's bookings — multi-tenancy quietly undone by a
            # missing key.
            config["business"]["id"] = row["id"]
            # Which vector collection this business retrieves from. Normally
            # its own slug; a demo clone borrows its template's collection
            # until the visitor publishes a knowledge-base change of their
            # own. NULL on rows created before the column existed, which is
            # why the fallback is the slug rather than an error.
            config["business"]["collection"] = (
                row["rag_collection"] or row["slug"]
            )

            # And a demo can never reach a real calendar. Both template
            # businesses carry a live Google calendar_id in their YAML, and a
            # clone shares that file — so without this, a visitor's pretend
            # 9am booking would land in the calendar a real business runs its
            # week from, and their cancellation would delete a real job.
            # Forced here, after the overrides, for the same reason the slug
            # is: it has to be unreachable from anything anyone can type.
            if row.get("is_demo"):
                config.setdefault("calendar", {})["provider"] = "simulated"

    # Every link to a service by name, pointed at its current name: a
    # service renamed on Settings keeps its notice, length, questions and
    # cancellation rules (services.py).
    import services
    services.apply(config)
    # And every link to a knowledge-base section by title (menu prices,
    # topping lists, notice lines) at the title it has now (section_links).
    if business_id is not None:
        import section_links
        section_links.follow(config, business_id)

    # The hours customers are told, made from the weekly table bookings
    # follow (after the owner's overrides): one copy, so the two can't
    # disagree. Its keys are made 0-6 ints whatever JSON stored them as.
    import scheduling
    sched = config.setdefault("calendar", {}).setdefault("scheduling", {})
    if sched.get("business_hours"):
        sched["business_hours"] = {d: list(span) for d, span in
                                   scheduling.weekly_hours(sched["business_hours"]).items()}
        config.setdefault("business", {})["hours"] = scheduling.hours_text(
            sched["business_hours"])

    # Resolve the persona preset into actual persona text.
    preset = config.get("bot", {}).get("persona_preset")
    if preset:
        personas = load_personas()
        config.setdefault("bot", {})["persona"] = personas.get(
            preset, personas.get("warm", "")
        )

    log.info(f"Loaded config for: {config['business']['name']}")
    return config

def get_nested(config, dotted_field, default=None):
    """Read a dotted path from a nested dict: 'business.phone'."""
    target = config
    for part in dotted_field.split("."):
        if not isinstance(target, dict) or part not in target:
            return default
        target = target[part]
    return target



def substitute(text, config):
    """Replace {placeholder} tokens in a rule reply template with real values.

    Called at rule-match time (not load time) so every reply gets the
    current request's business values. Accepts config as an explicit
    parameter rather than reading from a global.

    Supported placeholders:
        {business_name}     business.name
        {phone}             business.phone
        {emergency_phone}   business.emergency_phone, else business.phone
        {hours}             business.hours
        {address}           business.address
        {service_area}      business.service_area
        {services_examples} first two services joined with ", "
    """
    business = config["business"]
    services = config.get("services", [])

    # Build a comma-separated sample of services for booking prompts
    # e.g. "drain cleaning, leak repair"
    services_examples = ", ".join(services[:2]) if services else "our services"

    replacements = {
        "business_name":     business.get("name", ""),
        "phone":             business.get("phone", ""),
        "emergency_phone":   business.get("emergency_phone") or business.get("phone", ""),
        "hours":             business.get("hours", ""),
        "address":           business.get("address", ""),
        "service_area":      business.get("service_area", ""),
        "services_examples": services_examples,
    }

    for key, value in replacements.items():
        text = text.replace(f"{{{key}}}", str(value))

    return text