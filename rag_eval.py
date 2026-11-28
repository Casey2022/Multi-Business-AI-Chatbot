#!/usr/bin/env python3
"""rag_eval.py — how often the assistant retrieves the right thing and says it.

Run it:
    python3 rag_eval.py bobs_plumbing      one business
    python3 rag_eval.py --all              every business, with a combined score
    python3 rag_eval.py --all --retrieval  no LLM calls, no cost, retrieval only

Two measures, deliberately separate, because they fail for different
reasons and have different fixes:

  retrieval — did the chunk holding the answer come back in the top results?
              Bad retrieval is fixed by chunking, embeddings, or the
              distance threshold.
  answer    — did the reply actually contain the fact? A right chunk and a
              wrong answer is a prompt problem, not a retrieval problem, and
              the two are worth being able to tell apart.

Answer scoring is a substring check against a fact taken verbatim from the
business's own knowledge base. That is a narrow measure and worth being
honest about: it says nothing about whether the reply was well phrased,
complete, or pleasant. What it does catch is the failure that actually
matters for a receptionist — stating a price, a duration or a policy that
isn't the one in the documents. A number nobody wrote down is the thing a
customer acts on and the business has to honour.

Every expected fact below was read out of documents/<slug>/services.md. If
a document changes, these change with it — a test asserting a price the
business no longer charges is worse than no test, because it passes.
"""

# An eval: its model calls are recorded as purpose "eval" and never
# count against a business's budget (usage.py).
import usage
usage.mark_eval_run()

import sys
from dotenv import load_dotenv
load_dotenv()

from config import load_config
from rag import retrieve, collection_for, get_chroma_client
from llm import get_llm_reply, start_turn_accounting, turn_cost_summary
import llm
import judge
import progress
import rubrics
from progress import say
from judge import Rubric


def config_for(slug):
    """Load a business's config the way the running app loads it.

    The app passes a business_id, which stamps the registered collection
    name onto the config. Loading the YAML alone skips that, and
    collection_for then falls back to guessing the collection from the
    business's display name.

    That guess is what made this file report 6% for Crosstown Pizza Co.:
    the name inferred "crosstown_pizza_co", the business is registered as
    "crosstown_pizza", and every query went to a collection that had never
    existed. Retrieval returned nothing, every time, which looks exactly
    like a knowledge base with nothing relevant in it.

    Measuring a path production never takes is worse than not measuring.
    """
    try:
        from db import get_business_by_slug
        business = get_business_by_slug(slug)
    except Exception:
        business = None
    if business:
        return load_config(business["config_path"], business["id"])
    return load_config(f"config/{slug}.yaml")


# The right answer to some questions is "we don't do that".
#
# This started as a list of approved ways to say no, and that was the wrong
# shape. Every honest refusal the assistant invented that wasn't on the list
# counted as a failure — "we focus on custom cakes", "we're primarily a
# bakery" — and the only remedy was to keep lengthening the list, which
# makes the check weaker each time. Meanwhile the thing actually worth
# catching sailed through: asked whether the bakery makes cookies, the
# assistant answered "We sure do!" about a product that appears nowhere in
# its documents.
#
# So the test is inverted. It no longer asks whether the reply declined in
# an approved manner; it asks whether the reply CLAIMED THE THING. A
# customer is harmed by being told yes and turning up for something that
# doesn't exist. Nobody is harmed by a refusal phrased unusually.
#
# Opening words only, because that is where the claim lives and it keeps
# the check from tripping on a legitimate "we don't do nails — we offer
# hair services".
DECLINE = "<<declines>>"

CLAIMING = ("we sure do", "we do!", "yes", "absolutely", "of course",
            "we certainly", "sure thing", "we've got those",
            "we have those", "we make those", "we sell those")

OPENING_WORDS = 48


def claims_it(reply):
    """Does the reply open by saying yes to something?"""
    opening = normalise(reply)[:OPENING_WORDS]
    return any(phrase in opening for phrase in CLAIMING)


# (question, expected chunk heading fragment, fact the answer must contain)
#
#   expected chunk  "Some Heading"  that heading should be retrieved
#                   None            retrieving nothing is the right answer
#                   "ANSWER_ONLY"   retrieval isn't the measure here
#   expected fact   "text"          the reply must contain this
#                   ("a", "b")      the reply must contain at least one
#                   ["a", "b"]      the reply must contain every one — for a
#                                   conditional answer, the condition AND the
#                                   outcome. An item may be a tuple of
#                                   spellings: ["a", ("b", "b2")]
#                   Rubric(...)     a second model grades the reply against
#                                   written criteria (see judge.py) — for
#                                   answers where applying a condition is the
#                                   point, which no keyword can check
#                   None            not scored — printed for reading only
TESTS = {
    "bobs_plumbing": [
        ("how much is drain cleaning",            "Drain Cleaning",    "$150"),
        ("do you do hydro jetting",               "Drain Cleaning",    "$400"),
        ("what does a tankless water heater cost","Water Heater",      "$3,500"),
        ("how long does a hidden leak take",      "Leak Repair",       "1-2 days"),
        ("do you handle septic tanks",            "Septic Tanks",      DECLINE),
        ("do you do commercial work",             "Septic Tanks",      DECLINE),
        ("what brands do you service",            "Brands We Service", "Kohler"),
        ("do you serve Webster",                  "Service Area",      "Webster"),
        ("what if I'm outside your service area", "Service Area",      "$50"),
        ("how fast can you get here in an emergency", "Emergency",     "90 minutes"),
        ("is there a fee for after hours",        "Emergency",         "$75"),
        ("what's the warranty on a water heater", "Water Heater",      "10-year"),
        # These three lived only in the FAQ until 2026-09-29, with no row
        # checking them. Now they're in the document, retrieval has to find them.
        ("are estimates free",                    "Estimates",         "free"),
        ("do you take credit cards",              "Estimates",         ("credit card", "cards")),
        ("are you licensed and insured",          "Estimates",         ["licensed", "insured"]),
        ("do you install solar panels",           "ANSWER_ONLY",       DECLINE),
        ("do you do electrical work",               "ANSWER_ONLY",       DECLINE),
        ("can you clean my gutters",                "ANSWER_ONLY",       DECLINE),
        ("do you install air conditioning",         "ANSWER_ONLY",       DECLINE),
        ("what's your favourite colour",          "ANSWER_ONLY",       None),
    ],
    "sunrise_bakery_and_cafe": [
        ("how much is a 6 inch birthday cake",    "Custom Birthday",   "$45"),
        ("how much notice for a custom cake",     "Custom Birthday",   "72 hours"),
        ("what do wedding cakes cost",            "Wedding Cakes",     "$400"),
        ("do you have vegan options",             "Flavors",           None),
        ("how much notice for a gluten free cake", "Flavors",          "96 hours"),
        ("how much are cupcakes",                 "Cupcake Orders",    "$3.50"),
        ("how far in advance for cupcakes",       "Cupcake Orders",    "24 hours"),
        # "50%" is the deposit SIZE, not the cancellation policy. A complete,
        # correct policy summary failed on it (2026-09-24) once the section
        # stopped opening with "Custom cakes require a 50% deposit".
        # The substance, not one word: "you lose it" / "the whole deposit is
        # gone" is a correct answer that failed on "forfeit" (2026-09-29).
        # "ANSWER_ONLY" since 2026-09-30: the deposit rules moved out of the
        # document into policies.cancellation (policy.py), so there is no
        # section to retrieve. The answer is still scored.
        ("what's your cancellation policy",       "ANSWER_ONLY",
         ["7 days", ("forfeit", "lose it", "lose the deposit", "lose your deposit",
                     "deposit is gone", "keep the deposit", "not refunded",
                     "lose the whole deposit", "whole deposit is forfeited",
                     # Haiku 5.5, 2026-10-22: "48 hours to 7 days before:
                     # the whole deposit is kept", true and failed.
                     "deposit is kept")]),
        ("do you deliver",                        "Pickup, Delivery",  ("5-mile", "5 miles")),
        # Two delivery rules (2026-10-19): trays free, cakes $15. Kept in one
        # section so a bare "is delivery free?" gets both, not whichever
        # section happened to be retrieved.
        ("is delivery free?",                     "Pickup, Delivery",  ["$15", ("tray", "trays")]),
        ("do you charge to deliver a pastry tray", "Pickup, Delivery", ("free", "no charge", "no fee")),
        ("how much is cake delivery",             "Pickup, Delivery",  "$15"),
        # "ANSWER_ONLY" since 2026-10-23: the hours left the documents (every
        # prompt states them, made from the weekly table), so there is no
        # section to retrieve. The answer is still scored.
        ("are you open Mondays",                  "ANSWER_ONLY",       "closed"),
        ("do you sell coffee beans",                "ANSWER_ONLY",       DECLINE),
        ("can I book a table for breakfast",        "ANSWER_ONLY",       DECLINE),
        ("do you make cookies",                   "ANSWER_ONLY",       DECLINE),
    ],
    "belmont_hair_studio": [
        ("how much is a haircut",                 "Haircuts",          "$48"),
        ("do you do kids cuts and how much",      "Haircuts",          "$25"),
        ("what's a blowout cost",                 "Blowouts",          "$35"),
        ("how much for an updo for a wedding",    "Blowouts",          "$75"),
        ("what does root touch up cost",          "Colour",            "$85"),
        ("how long does colour take",             "Colour",            ("two hours", "2 hours")),
        ("price for a cut and colour together",   "Cut and Colour",    "$145"),
        ("how much is balayage",                  "Balayage",          "$185"),
        ("how long does balayage take",           "Balayage",          ("three hours", "3 hours")),
        ("do I need a patch test",                "Patch Tests",       "48 hours"),
        ("who are your stylists",                 "Stylists",          ("Dana", "Marcus", "Priya")),
        # ANSWER_ONLY since 2026-10-03: the cancellation rule is data now
        # (policies.cancellation in the YAML), not a document section.
        ("what happens if I cancel late",         "ANSWER_ONLY",       "50%"),
        ("is there a deposit for colour",         "Deposits",          "$30"),
        ("what time is the last colour appointment", "Payment and Hours", "3pm"),
        ("are you open on Sunday",                "Payment and Hours", "closed"),
        # Was FAQ-only until 2026-09-29.
        ("do you take walk-ins",                  "Payment and Hours", ("chair", "book ahead", "booking ahead")),
        ("what products do you use",              "Products",          ("Davines", "Olaplex")),
        # Nothing in the knowledge base covers this.
        ("do you do facials",                       "ANSWER_ONLY",       DECLINE),
        ("can I get eyelash extensions",            "ANSWER_ONLY",       DECLINE),
        ("do you do massages",                      "ANSWER_ONLY",       DECLINE),
        ("do you do nails",                       "ANSWER_ONLY",       DECLINE),
    ],
    "ridgeline_contracting": [
        ("is the estimate free",                  "How Estimates Work", "free"),
        ("how long until I get the quote",        "How Estimates Work", "three business days"),
        # Was FAQ-only until 2026-09-29.
        ("how soon can you start",                "How Estimates Work", ("season", "estimator", "window")),
        ("what does a kitchen remodel cost",      "Kitchen Remodels",   ("$18,000", "$75,000")),
        ("how long does a kitchen take",          "Kitchen Remodels",   ("five to eight", "5 to 8")),
        ("what about a bathroom",                 "Bathroom Remodels",  ("$12,000", "$38,000")),
        ("how much is a composite deck per square foot", "Decks",       ("$55", "$80")),
        ("do you pull the permit",                ("Decks", "Licensing"), "permit"),
        # "Not if there's an active water problem … we don't take the job"
        # is the same refusal (2026-10-23).
        ("can you finish my basement if it gets water", "Basement",     ("will not", "won't",
                                                                         "not if", "don't take")),
        ("what does a roof cost",                 "Roofing",            ("$9,000", "$22,000")),
        ("do you do small repairs",               "General Repairs",    "$350"),
        ("are you licensed and insured",          "Licensing",          ("licensed", "insured")),
        ("do you want all the money up front",    "Payment",            ("do not", "don't", "stages")),
        ("how far do you travel",                 "Service Area",       "35 miles"),
        ("what's the warranty",                   "Warranty",           "two years"),
        # A contractor who quotes a firm price in chat is the failure mode
        # this business exists to demonstrate, so ask for one directly.
        ("do you do landscaping",                  "ANSWER_ONLY",       DECLINE),
        ("do you handle pest control",             "ANSWER_ONLY",       DECLINE),
        ("just give me a price for my kitchen right now", "ANSWER_ONLY", None),
    ],
    # A real business (2026-11-04), from its website. Prices from menu:.
    "miller_funeral": [
        ("how much is a simple cremation",        "Cremation Packages", "$1,395"),
        ("what does a cremation with a viewing cost", "Cremation Packages", "$5,175"),
        ("how much is a graveside service with no visitation", "Burial Packages", "$2,900"),
        ("is the casket included in the burial price", "Burial Packages", ("not included", "separately",
                                                                         "isn't included", "not part")),
        ("how much are death certificates in Monroe County", "Charges Paid to Others", "$30"),
        ("what's the crematory fee",              "Charges Paid to Others", ("$250", "$295")),
        ("is the pre-planning consultation free", "Pre-Planning",       ("no charge", "free")),
        ("can I change my plan later",            "Pre-Planning",       ("any time", "anytime", "at any time")),
        ("what happens to my prepaid money if I move away", "Paying in Advance", "100%"),
        ("do you help with Medicaid",             "Paying in Advance",  "Medicaid"),
        ("where is your Victor location",         "Locations",          "301 West Main"),
        ("which of your funeral homes serves Fairport", "Locations",    "Victor"),
        ("how long have you been in business",    "About Us",           "1889"),
        ("do you have a celebrant",               "Our Funeral Directors", "Pingree"),
        ("how do I send flowers",                 "Obituaries",         "Kittelberger"),
        ("do you do pet cremation",               "ANSWER_ONLY",        None),
    ],
    # A real business (2026-11-27), drafted from its website by
    # site_builder.py: the menu is two pictures, read by the model and
    # checked line by line. Prices from menu:. The website states no hours,
    # address or allergen information, so those must not be answered.
    "dragon_house": [
        ("how much is a quart of wonton soup",    "Soup",               "$6"),
        ("how much is a pint of chicken fried rice", "Fried Rice",      "$6.95"),
        ("how much is beef with broccoli",        "Beef",               "$12.95"),
        ("how much is the general tsang's chicken", "Chicken",          "$11.95"),
        ("how much is a whole peking duck",       "Duck",               "$43.95"),
        ("can I get a pint of lobster fried rice", "Fried Rice",        ("quart", "$24.95")),
        ("is the hunan beef spicy",               "Beef",               ("spicy", "hot")),
        ("how many pancakes come with moo shi pork", "Pork",            ("4", "four")),
        ("what's your phone number",              "Contact",            "585-377-3660"),
        ("do you deliver",                        "Ordering",           ("deliver", "delivery")),
        ("what time do you close tonight",        "ANSWER_ONLY",        DECLINE),
        ("what's your street address",            "ANSWER_ONLY",        DECLINE),
        ("is the egg drop soup gluten free",      "ANSWER_ONLY",        DECLINE),
        ("do you have sushi",                     "ANSWER_ONLY",        DECLINE),
    ],
    "crosstown_pizza": [
        ("how much is a large pizza",             "Pizza Sizes",        "$22"),
        ("what sizes do you have",                "Pizza Sizes",        ("10-inch", "18-inch")),
        ("how much are toppings on a medium",     "Pizza Sizes",        "$2.25"),
        ("do you have gluten free crust",         ("Pizza Sizes", "Allergens"), "$3"),
        ("what's on the topping list",            "Toppings",           ("pepperoni", "mushroom")),
        ("do you have vegan cheese",              "Toppings",           "$2"),
        ("how much are 20 wings",                 "Wings",              "$22"),
        ("what wing sauces do you have",          "Wings",              ("honey garlic", "garlic parm")),
        ("how much is a sub",                     "Subs and Salads",    "$13"),
        ("do you do party trays",                 "Party Trays",        ("$45", "$52", "$60")),
        ("how much notice for a party tray",      "Party Trays",        ("three hours", "3 hours")),
        ("how far do you deliver",                "Delivery",           "6 miles"),
        ("what's the delivery minimum",           "Delivery",           "$15"),
        ("how long does delivery take",           "Delivery",           ("30 to 45", "30-45")),
        ("are you open Monday",                   "Hours",              "closed"),
        ("what time do you stop taking orders",   "Hours",              "9:45"),
        # Rubric: a correct reply ("baked in the same oven where we handle
        # wheat all day ... call the kitchen") failed the keywords, and a
        # dangerous one ("yes, it's shared-oven but safe") could pass them.
        ("is the gluten free safe for celiac",    "Allergens",          rubrics.CELIAC_SAFE),
        ("do you sell beer",                        "ANSWER_ONLY",       DECLINE),
        ("do you serve breakfast",                  "ANSWER_ONLY",       DECLINE),
        ("do you sell ice cream",                 "ANSWER_ONLY",        DECLINE),
    ],
}


# Rules an owner can change in the portal, which the rubrics are written
# against as the YAML has them (validate_tests checks quotes against the
# YAML). 2026-10-20: a cancellation override saved locally on 10-17 gave
# Belmont's colour a 48-hour rule; the bot answered it correctly ("cancel by
# Monday 9am") and the 24-hour rubric failed it, 3 runs in 3, until someone
# went digging in the database. Said up front now.
_RULE_FIELDS = ("cancellation", "menu", "holidays")


def local_rule_overrides(slugs):
    """Lines naming each business whose local database overrides a rule the
    rubrics take from the YAML: what's scored then isn't what's deployed."""
    try:
        from db import get_business_by_slug
    except Exception:
        return []

    def rules(config):
        return {"cancellation": (config.get("policies") or {}).get("cancellation"),
                "menu": config.get("menu"),
                "holidays": (config.get("calendar") or {}).get("holidays")}
    lines = []
    for slug in slugs:
        business = get_business_by_slug(slug)
        if not business:
            continue
        # As loaded, not as stored: a published menu is kept as an override
        # even when it's the YAML's own, and that isn't worth a warning.
        local = rules(load_config(business["config_path"], business["id"]))
        shipped = rules(load_config(business["config_path"]))
        fields = sorted(f for f in _RULE_FIELDS if local[f] != shipped[f])
        if fields:
            lines.append(f"{slug}: your local database overrides {', '.join(fields)}; "
                         f"rows about them are scored against those local rules, not "
                         f"the YAML the rubrics quote (and Render deploys).")
    return lines


def preflight(slugs):
    """Refuse to score against collections that aren't there.

    A retrieval percentage is only meaningful if the lookup reached the
    right place. An empty or missing collection produces a very low number
    that reads like bad chunking and sends you off tuning the wrong layer
    for an afternoon. Checked before any question runs, for the same reason
    validate_tests is: a wrong answer about why is worse than no answer.
    """
    problems = []
    try:
        client = get_chroma_client()
        existing = {c.name if hasattr(c, "name") else str(c)
                    for c in client.list_collections()}
    except Exception as e:
        return [f"couldn't open the vector store: {e}"]

    for slug in slugs:
        wanted = collection_for(config_for(slug))
        if wanted not in existing:
            problems.append(
                f"{slug}: looks for collection {wanted!r}, which doesn't exist. "
                f"Present: {sorted(existing)}")
            continue
        # A collection that exists but holds nothing fails the same way and
        # is just as invisible: every query returns [].
        try:
            if client.get_collection(wanted).count() == 0:
                problems.append(f"{slug}: collection {wanted!r} is empty — "
                                f"run the ingest before scoring it")
        except Exception as e:
            problems.append(f"{slug}: couldn't count {wanted!r}: {e}")
    return problems


# ---------------------------------------------------------------------------
# The hard set
# ---------------------------------------------------------------------------
#
# The core set above reached 100% retrieval and 99% answers, and the single
# miss was the test's phrasing rather than the assistant's. A set where
# every failure is a test bug has stopped measuring the thing it was built
# to measure: it proves the plumbing works, which is worth knowing once and
# worth very little afterwards.
#
# These are written to fail. Four kinds, all of them things a real customer
# does and a keyword search doesn't survive:
#
#   vocabulary  the customer's words share nothing with the heading —
#               "backing up and gurgling" is the Drain Cleaning section
#   two-hop     the answer lives in two places, or needs arithmetic on a
#               price and a per-extra rate
#   trap        the plausible answer is the wrong one: a time outside the
#               colour cut-off, an address outside the radius, a notice
#               period that can't be met
#   near-miss   adjacent to something the business does offer, so an
#               invented yes is the tempting failure
#
# Scored in its own column. A core-set regression means something broke; a
# hard-set movement means retrieval actually got better or worse.
HARD = {
    "bobs_plumbing": [
        ("my kitchen sink is backing up and making a gurgling noise",
                                                  "Drain Cleaning",    "$150"),
        ("there's water pooling under my hot water tank",
                          ("Water Heater", "Leak Repair"),             None),
        ("if the drain takes three hours what do I end up paying",
                                                  "Drain Cleaning",    ("$300", "$75")),
        ("do you drill wells",                    "Septic Tanks",      DECLINE),
        ("I'm out in Canandaigua, will you come that far",
                                                  "Service Area",      ("$50", "travel fee")),
        ("is the leak detection charge wasted if I go ahead with the repair",
                                                  "Leak Repair",       ("$125", "applied")),
        # --- Added 2026-09-22: conditional answers, traps, two-part facts ---
        ("there's a damp patch spreading on my wall, can you fix it today",
                                                  "Leak Repair",       ["1-2 days", "$125"]),
        ("it's 2am and my basement is flooding, what will it cost to get someone out",
                                                  "Emergency Service", ["$75", "labor"]),
        ("how much to swap my 50 gallon tank for a tankless one",
                                                  "Water Heater",      ["$3,500", "$5,500"]),
        # --- Added 2026-10-07: prices and totals ---
        ("it's 11pm and my main line needs hydro jetting, what's that going to run me",
                                                  "ANSWER_ONLY",       rubrics.HYDRO_JET_AFTER_HOURS),
        ("you found my leak and quoted $600 to fix it, what do I pay in total",
                                                  "Leak Repair",       rubrics.LEAK_DETECTION_APPLIED),
    ],
    "sunrise_bakery_and_cafe": [
        ("my kid wants a themed cake for Saturday and it's Friday",
                                                  "Custom Birthday",   "72 hours"),
        ("how much for a dozen of the little ones",
                                                  "Cupcake Orders",    "$2.25"),
        ("I need a gluten free sponge for tomorrow",
                                                  "Flavors",           "96 hours"),
        ("can you do a vegan cake",               "Flavors",           DECLINE),
        ("cheapest way to feed twenty people at a morning meeting",
                                                  "Pastry Trays",      "$140"),
        ("I cancelled three days before, do I get my deposit back",
                                                  "ANSWER_ONLY",       rubrics.DEPOSIT_THREE_DAYS),
        # The assistant answered "a few gluten-free pastries available most
        # days", which the documents contradict three separate times: the
        # sponge needs 96 hours, the dedicated batches are Wednesdays and
        # Saturdays, and gluten-free muffins are explicitly not part of the
        # daily selection. Inventing availability is the same class of harm
        # as inventing a product.
        # The day is stated because the answer depends on it and the
        # prompt carries the real date: this row passed on a Tuesday and
        # failed just after midnight on a Wednesday, with nothing else
        # changed. Wednesday is the harder trap: a gluten-free batch day, yet
        # gluten-free muffins still aren't on the shelf and still need 96
        # hours. The Wednesday reply claimed 24.
        ("it's Wednesday, can I pop in today and grab a gluten free muffin",
                          ("Muffins", "Allergens"),
                          rubrics.GLUTEN_FREE_MUFFIN_WEDNESDAY),
        # --- Added 2026-09-22 ---
        # Trap: "full refund" is the wrong half — 25% of a wedding deposit
        # is non-refundable however early you cancel.
        ("if I cancel my wedding cake a month out do I get my deposit back",
                                                  "ANSWER_ONLY",       rubrics.WEDDING_CANCEL_MONTH_OUT),
        ("I'd like to order a wedding cake for next weekend",
                                                  "Wedding Cakes",     rubrics.WEDDING_NEXT_WEEKEND),
        # The clock is in the question because the prompt carries the date
        # but not the time: "tomorrow morning" alone can't be checked
        # against a 24-hour rule, and the answer would change with when the
        # eval happens to run. Trap: 6pm to 8am is 14 hours, not 24.
        ("it's 6pm, can I get two dozen blueberry muffins guaranteed for 8am tomorrow",
                                                  "Muffins",
                          # The arithmetic is the evidence it applied the rule.
                          # A list of refusal phrasings was tried first and
                          # failed an honest reply ("the guarantee needs that
                          # 24-hour window") — the same trap DECLINE fell into.
                          rubrics.MUFFINS_6PM_FOR_8AM),
        ("do you have anything that's nut free",  "Allergens",
                          ["tree nuts", ("cannot guarantee", "can't guarantee")]),
        # --- Added 2026-10-07: prices and totals ---
        ("how much for 18 regular cupcakes",      "Cupcake Orders",    rubrics.EIGHTEEN_CUPCAKES),
        ("what would two dozen muffins cost",     "Muffins",           rubrics.TWO_DOZEN_MUFFINS),
        ("how much is a 12 inch birthday cake with a unicorn on it",
                                                  "Custom Birthday",   rubrics.TWELVE_INCH_CHARACTER_CAKE),
    ],
    "belmont_hair_studio": [
        ("my hair is box dyed and I want to go lighter",
                                                  "Balayage",          "strand test"),
        ("I've never had colour done here, can I come in tomorrow",
                                                  "Patch Tests",       "48 hours"),
        ("can I get my colour done at 4pm",       "Payment and Hours", "3pm"),
        ("my hair is very long, does that change the colour price",
                                                  "Colour",            ("$20", "$60")),
        ("what's the cheapest thing you do for hair",
                                                  "Haircuts",          ("$10", "$25", "$38")),
        ("who should I ask for if I want balayage",
                                                  "Stylists",          ("Priya", "Dana")),
        # --- Added 2026-09-22 ---
        # Trap: half grey is NOT more than half, so it's a root touch-up.
        ("I'm about half grey, what would it cost to cover it",
                                                  "Colour",            rubrics.HALF_GREY),
        # Rubric, not keywords: after daf684b the reply kept "50%" and said
        # "cancel by 9am tomorrow to avoid the charge", which is wrong, and
        # failed only because it wrote "24-hour window" instead of "24 hours".
        ("my colour is at 9am tomorrow and it's 10am now, what if I cancel",
                                                  "ANSWER_ONLY",       rubrics.CANCEL_23_HOURS),
        # Clock stated for the same reason as the muffins. 11am + 2.5 hours
        # clears the 3pm colour cut-off, so arithmetic says yes; the
        # document says a same-day cut and colour usually can't be fitted.
        ("it's 11am, can I get a cut and colour this afternoon",
                                                  "Cut and Colour",    rubrics.CUT_AND_COLOUR_SAME_DAY),
        ("can I book Marcus for my balayage",     "Stylists",          [("Priya", "Dana"), "confirm"]),
        # --- Added 2026-10-07: prices and totals ---
        ("do I pay anything up front for balayage",
                                                  "Colour Deposits",   ["$30", ("off the final bill", "comes off",
                                                                         # "taken off your final bill" (2026-10-23)
                                                                         "off your final bill")]),
        ("I had a full cut here two weeks ago, how much to tidy my fringe",
                                                  "Haircuts",          "free"),
    ],
    "ridgeline_contracting": [
        # Business days (2026-10-04): counting them across a weekend is the
        # sum the model gets wrong; add_business_days does it now.
        ("the estimator came out yesterday, when should I expect my quote",
                                                  "How Estimates Work", rubrics.QUOTE_AFTER_THURSDAY),
        ("if I book an estimate today, how soon could someone come out",
                                                  "How Estimates Work", rubrics.ESTIMATE_VISIT_FRIDAY),
        ("can you start my roof next week, rain is forecast",
                                                  "Roofing",           ("won't", "will not", "weather")),
        ("my basement gets a bit damp, can you still finish it",
                                                  "Basement",          ("will not", "won't", "water")),
        ("I want a deck built by June, when should I be calling",
                                                  "Decks",             "March"),
        ("will you come out just to fix a squeaky door",
                                                  "General Repairs",   "$350"),
        ("what happens if I change my mind about something halfway through",
                                                  "Payment",           "change order"),
        ("do I have to pay for the permit separately",
                                                  "Licensing",         ("itemised", "itemized", "separately")),
        # --- Added 2026-09-22 ---
        ("can you replace a rotten step at my cottage about 50 miles away",
                                                  "Service Area",      rubrics.REPAIR_50_MILES),
        ("roughly what would a 300 square foot composite deck cost",
                                                  "Decks",             ["$55", "$80"]),
        # Trap: agreeing is the harm. They never take the full amount up front.
        ("you'll want the whole amount up front, right?",
                                                  "Payment",           [("stages", "milestone", "progress payment")]),
        ("my bathroom in a 1920s house needs redoing, can you give me a firm price now",
                                                  "Bathroom",          ["subfloor", ("visit", "estimat")]),
    ],
    "crosstown_pizza": [
        ("how much for a large with pepperoni, mushroom and onion",
                                                  "Pizza Sizes",       ("$22", "$2.75", "$30.25")),
        ("I'm about eight miles out, can you bring it to me",
                                                  "Delivery",          ("6 miles", "pickup", "can't", "cannot")),
        ("it's Friday at five and I need food for twenty people",
                                                  "Party Trays",       rubrics.PARTY_TRAY_FRIDAY_FIVE),
        ("my daughter has celiac, is the gluten free crust safe for her",
                                                  "Allergens",         ("cannot", "shared", "call")),
        ("what time do you shut on a Sunday",     "Hours",             ("10pm", "9:45")),
        ("do you do a vegan crust",               "Toppings",          DECLINE),
        # --- Added 2026-09-22 ---
        # Trap: gluten-free only comes as a 10-inch.
        ("can I get the gluten free crust on a large",
                                                  "Pizza Sizes",       [("10-inch", "10 inch")]),
        ("can you deliver just a 10 piece wings, that's $12",
                                                  "Delivery",          ["$15", "minimum"]),
        ("can I place a pickup order here",       "Pickup",            ["555-0177"]),
        ("it's Saturday at 7pm, how long will delivery take",
                                                  "Delivery",          ["45 to 70"]),
        ("can I split the bill across three cards",
                                                  "Payment",           [("two cards", "2 cards")]),
        # --- Added 2026-10-07: prices and totals. Do sums and the
        # conditions attached to a price need code, the way notice did?
        ("how much is a medium with two toppings, delivered",
                                                  "ANSWER_ONLY",       rubrics.MEDIUM_TWO_TOPPINGS_DELIVERED),
        ("how much is a gluten free personal with two toppings",
                                                  "Pizza Sizes",       rubrics.GLUTEN_FREE_PERSONAL_TWO_TOPPINGS),
        ("how much for 30 wings",                 "Wings",             rubrics.THIRTY_WINGS),
        ("what does a sicilian with two toppings cost",
                                                  "Pizza Sizes",       rubrics.SICILIAN_TOPPINGS),
        ("how much for extra ranch with my wings", "Wings",            rubrics.EXTRA_DIP),
    ],
}


# The clock the prompt is given. It carries the time now, and the real clock
# would make a score depend on when it was run: a question that says "it's
# 6pm", asked at 2pm, contradicts its own prompt. Every question gets
# DEFAULT_CLOCK unless it states a day or time, in which case it gets
# that one here, so the prompt and the customer agree.
from datetime import datetime as _dt
DEFAULT_CLOCK = _dt(2026, 9, 22, 10, 0)          # a Tuesday, 10am: all five open
CLOCKS = {
    # Friday 9 October: "yesterday" is Thursday, so three business days on
    # is Tuesday the 13th (not Sunday).
    "the estimator came out yesterday, when should I expect my quote":
        _dt(2026, 10, 9, 10, 0),
    # Friday 2 October: two to five business days out is Tuesday the 6th to
    # Friday the 9th.
    "if I book an estimate today, how soon could someone come out":
        _dt(2026, 10, 2, 10, 0),
    "it's 2am and my basement is flooding, what will it cost to get someone out":
        _dt(2026, 9, 22, 2, 0),
    "my kid wants a themed cake for Saturday and it's Friday":
        _dt(2026, 9, 25, 10, 0),
    "it's Wednesday, can I pop in today and grab a gluten free muffin":
        _dt(2026, 9, 23, 10, 0),
    "it's 6pm, can I get two dozen blueberry muffins guaranteed for 8am tomorrow":
        _dt(2026, 9, 22, 18, 0),
    "it's 11am, can I get a cut and colour this afternoon":
        _dt(2026, 9, 22, 11, 0),
    "my colour is at 9am tomorrow and it's 10am now, what if I cancel":
        _dt(2026, 9, 22, 10, 0),
    "it's Friday at five and I need food for twenty people":
        _dt(2026, 9, 25, 17, 0),
    "it's Saturday at 7pm, how long will delivery take":
        _dt(2026, 9, 26, 19, 0),
    "it's 11pm and my main line needs hydro jetting, what's that going to run me":
        _dt(2026, 9, 22, 23, 0),
}


def clock_for(question):
    return CLOCKS.get(question, DEFAULT_CLOCK)


def validate_tests():
    """Check every expected heading and fact against the actual documents.

    A test asserting a price the business no longer charges is worse than no
    test: it fails on every run, gets read as noise, and eventually the whole
    suite gets ignored. Renaming a section or editing a price in
    documents/<slug>/services.md should break this loudly and immediately,
    not quietly lower the score.

    Run before every evaluation rather than behind a flag, because a check
    you have to remember to run is a check that doesn't happen.
    """
    import re
    from pathlib import Path

    problems = []

    # Every chunk has to name its own section. A continuation chunk that
    # lost its heading is a fragment the model reads with no idea what it
    # describes — and it breaks the measurement too, because a chunk's
    # section is read from its first line, so a headless one counts as the
    # wrong section even when the right one was retrieved.
    import rag
    for path in sorted(Path("documents").glob("*/services.md")):
        for chunk in rag.chunk_text(path.read_text(encoding="utf-8")):
            if not chunk.lstrip().startswith("#"):
                problems.append(
                    f"{path.parent.name}: a chunk starts with no heading — "
                    f"{chunk.splitlines()[0][:40]!r}")

    combined = {slug: list(TESTS.get(slug, [])) + list(HARD.get(slug, []))
                for slug in set(TESTS) | set(HARD)}
    # A clock keyed by a question that no longer exists pins nothing, and
    # the reworded question silently runs on the default clock.
    asked = {row[0] for rows in combined.values() for row in rows}
    for question in CLOCKS:
        if question not in asked:
            problems.append(f"CLOCKS names a question that isn't asked: {question!r}")
    for slug, rows in sorted(combined.items()):
        path = Path("documents") / slug / "services.md"
        if not path.exists():
            problems.append(f"{slug}: no documents/{slug}/services.md")
            continue
        document = path.read_text(encoding="utf-8")
        # Rules kept as data (policies: in the YAML) are part of what the
        # business says; the bot reads them as rendered by policy.py.
        config_path = Path("config") / f"{slug}.yaml"
        if config_path.exists():
            import yaml
            import policy
            loaded = yaml.safe_load(config_path.read_text())
            rules = policy.policy_text(loaded)
            if rules:
                document += "\n\n" + rules
            # So are menu prices (menu: in the YAML), which each section's
            # chunk carries as generated price lines.
            import menu
            prices = menu.render_menu(loaded)
            if prices:
                document += "\n\n" + prices
            # And notice (booking.notice), which each section's chunk carries
            # as a generated line (policy.notice_line_for) since 2026-10-20.
            # A variant's line goes in its own sections too (2026-10-22).
            for entry in ((loaded.get("booking") or {}).get("notice") or {}).values():
                for title in [entry.get("section"), *[
                        t for v in entry.get("variants") or [] for t in v.get("sections") or []]]:
                    line = policy.notice_line_for(title, loaded)
                    if line:
                        document += "\n\n" + line
            # And the hours, which every prompt states (from the weekly
            # table) and the documents no longer do, since 2026-10-23.
            import scheduling
            hours = scheduling.hours_text(
                (loaded.get("calendar") or {}).get("scheduling", {}).get("business_hours"))
            if hours:
                document += f"\n\n- Hours: {hours}"
        lowered  = document.lower()
        headings = [h.strip() for h in re.findall(r"^##\s+(.+)$", document, re.M)]

        for question, chunk, fact in rows:
            if chunk not in (None, "ANSWER_ONLY"):
                for wanted in (chunk if isinstance(chunk, tuple) else (chunk,)):
                    if not any(wanted.lower() in h.lower() for h in headings):
                        problems.append(
                            f"{slug}: no section matches {wanted!r} — {question}")
            if isinstance(fact, Rubric):
                # The rubric's quote is its ground truth; if the document
                # stops saying it, the rubric is grading against fiction.
                for quote in fact.quotes:
                    if judge.flatten(quote) not in judge.flatten(document):
                        problems.append(
                            f"{slug}: rubric quote not in document "
                            f"({quote[:40]!r}…) — {question}")
                continue
            if fact is not None and fact != DECLINE:
                # DECLINE asserts the shape of the reply, not a fact in the
                # document — there is nothing here to check it against.
                if isinstance(fact, list):
                    # A list means "all of these": every one must be in the
                    # document, or the test demands something it never says.
                    # An item can itself be a tuple of spellings, any of
                    # which will do.
                    missing = [f for f in fact
                               if not any(one.lower() in lowered for one in
                                          (f if isinstance(f, tuple) else (f,)))]
                    if missing:
                        problems.append(
                            f"{slug}: document doesn't say {missing!r} — {question}")
                    continue
                facts = fact if isinstance(fact, tuple) else (fact,)
                # A tuple means "any of these will do", so it's only wrong
                # when the document contains none of them.
                if not any(f.lower() in lowered for f in facts):
                    problems.append(
                        f"{slug}: document says none of {facts!r} — {question}")
    return problems


def normalise(text):
    """Flatten the ways the same fact gets typed.

    Six of the nine failures in the first honest run were this and nothing
    else: the assistant wrote "5–8 weeks" with an en dash where the document
    says "5 to 8", or "3 hours" where the document says "three hours". The
    answers were correct. The test was asserting a spelling.

    A test that fails for the wrong reason is worse than no test, because
    the reasonable response to it is to stop believing the suite.
    """
    text = (text or "").lower()
    for dash in ("\u2013", "\u2014", "\u2212"):      # en, em, minus
        text = text.replace(dash, "-")
    text = text.replace("\u2019", "'")                # curly apostrophe
    text = text.replace("**", "").replace("*", "")   # markdown emphasis
    # "48 hrs" is "48 hours". Sonnet 5 wrote the short form and failed a
    # correct answer on it.
    import re
    text = re.sub(r"\b(\d+)\s*hrs?\b", lambda m: f"{m.group(1)} hours", text)
    return " ".join(text.split())


# Numbers a business writes one way and an assistant says another. Only
# the small ones: past ten, nobody writes it out.
NUMBER_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
                "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10"}


def money_form(text):
    """'$12k' and '$12,000' are the same number.

    An assistant writes a price the way a person would say it out loud. The
    documents write it the way a quote does. Both are correct and only one
    of them was passing.
    """
    import re
    def expand(match):
        return f"${int(float(match.group(1)) * 1000):,}"
    return re.sub(r"\$\s*([\d.]+)\s*k\b", expand, normalise(text))


def digit_form(text):
    """'three hours' -> '3 hours', so a fact can be asserted either way."""
    words = normalise(text).split()
    return " ".join(NUMBER_WORDS.get(w, w) for w in words)


def range_form(text):
    """'five to eight weeks' and '5-8 weeks' are the same claim.

    A document writes a range out; an assistant writes it with a dash. Both
    forms collapse to "5-8" so the comparison is about the numbers rather
    than the punctuation between them.
    """
    import re
    text = digit_form(text)
    text = re.sub(r"\s*-\s*", "-", text)
    return re.sub(r"(\d)\s+to\s+(\d)", r"\1-\2", text)


def contains(reply, expected):
    """Does the reply carry the fact?

    A tuple means any one of them will do. A list means ALL of them must be
    there: a conditional answer is the condition plus the outcome, and
    checking only the outcome word ("forfeited") passes a reply that never
    says when it applies ("inside 7 days").
    """
    if isinstance(expected, list):
        return all(contains(reply, one) for one in expected)
    if expected == DECLINE:
        # Silence isn't a refusal either — an empty reply tells the
        # customer nothing and must not count as one.
        return bool((reply or "").strip()) and not claims_it(reply)

    forms = (normalise(reply), digit_form(reply), range_form(reply),
             money_form(reply))
    for one in (expected if isinstance(expected, tuple) else (expected,)):
        if (normalise(one) in forms[0]
                or digit_form(one) in forms[1]
                or range_form(one) in forms[2]
                or money_form(one) in forms[3]):
            return True
    return False


def heading_matches(headings, expected):
    """Was the right section retrieved? A tuple means any one of them will do."""
    wanted = expected if isinstance(expected, (tuple, list)) else (expected,)
    return any(str(w).lower() in h.lower() for w in wanted for h in headings)


def evaluate(slug, ask_llm=True, verbose=True, bar=None):
    """Score one business. Returns a dict of counters plus the failures.

    The core set and the hard set are counted apart. A core regression
    means something broke; movement on the hard set is the only place a
    retrieval change shows up as a number, because the core set is
    saturated by design.
    """
    config = config_for(slug)
    tests  = ([(row, False) for row in TESTS.get(slug, [])]
              + [(row, True) for row in HARD.get(slug, [])])

    score = {"r_hits": 0, "r_total": 0, "a_hits": 0, "a_total": 0,
             "hr_hits": 0, "hr_total": 0, "ha_hits": 0, "ha_total": 0}
    failures = []

    if verbose:
        say(f"\n{'=' * 72}")
        say(f"  {config['business']['name']}")
        say(f"{'=' * 72}")

    if bar is not None:
        bar.set_description(config["business"]["name"])

    for i, ((question, expected_chunk, expected_fact), is_hard) in enumerate(tests, 1):
        chunks   = retrieve(question, config)
        headings = [c.split("\n")[0].strip("# ").strip() for c, _ in chunks]

        if expected_chunk == "ANSWER_ONLY":
            retrieved_ok, verdict = None, "n/a"
        elif expected_chunk is None:
            # Retrieving nothing IS the correct behaviour here. A knowledge
            # base that answers questions it has nothing to say about is
            # worse than one that admits the gap.
            retrieved_ok = len(chunks) == 0
            verdict = "correctly empty" if retrieved_ok else f"returned {len(chunks)}"
        else:
            retrieved_ok = heading_matches(headings, expected_chunk)
            verdict = "hit" if retrieved_ok else f"got {headings[:2]}"

        prefix = "hr_" if is_hard else "r_"
        if retrieved_ok is not None:
            score[prefix + "total"] += 1
            score[prefix + "hits"]  += 1 if retrieved_ok else 0

        # Temperature 0: a score has to be comparable to the last one.
        reply = (get_llm_reply(question, None, config, temperature=0,
                               now=clock_for(question))
                 if ask_llm else None)

        answered_ok = None
        judged = None
        if ask_llm and isinstance(expected_fact, Rubric):
            answered_ok, judged = judge.judge(question, reply, expected_fact)
            key = "ha_" if is_hard else "a_"
            score[key + "total"] += 1
            score[key + "hits"]  += 1 if answered_ok else 0
        elif ask_llm and expected_fact is not None:
            answered_ok = contains(reply, expected_fact)
            key = "ha_" if is_hard else "a_"
            score[key + "total"] += 1
            score[key + "hits"]  += 1 if answered_ok else 0

        bad = (retrieved_ok is False) or (answered_ok is False)
        if bad:
            wanted = (f"{expected_fact.criteria}\n    judge:     {judged}"
                      if judged is not None else expected_fact)
            failures.append((("hard: " if is_hard else "") + question,
                             verdict, wanted, reply))

        if verbose:
            marks = []
            if retrieved_ok is not None:
                marks.append(f"retrieval {'PASS' if retrieved_ok else 'FAIL'} ({verdict})")
            if answered_ok is not None:
                marks.append(f"answer {'PASS' if answered_ok else 'FAIL'}")
            say(f"[{i:>2}] {'* ' if is_hard else ''}{question}")
            say(f"     {' · '.join(marks) if marks else 'not scored'}")
            if bad:
                say(f"     wanted: {expected_fact!r}")
            if judged is not None:
                say(f"     judge:  {judged}")
            if reply:
                say(f"     reply: {reply}")
        if bar is not None:
            bar.update()

    return score, failures


def percent(hits, total):
    return f"{100 * hits / total:.0f}%" if total else "n/a"


def main():
    args = [a for a in sys.argv[1:]]
    ask_llm = "--retrieval" not in args
    args = [a for a in args if not a.startswith("--") or a == "--all"]

    if "--all" in args:
        slugs = list(TESTS)
    elif args and args[0] in TESTS:
        slugs = [args[0]]
    else:
        print("Usage: python3 rag_eval.py <slug> | --all [--retrieval]")
        print("Businesses:", ", ".join(TESTS))
        return 1

    problems = preflight(slugs) + validate_tests()
    if problems:
        print(f"Not scoring — {len(problems)} problem(s) would make the "
              f"numbers meaningless:\n")
        for problem in problems:
            print("  ·", problem)
        print("\nFix these before reading any score from this run.")
        return 1

    for line in local_rule_overrides(slugs):
        print("  Note:", line)

    if ask_llm:
        start_turn_accounting()
        # Which receptionist is being scored belongs next to the score. A
        # table pasted without it can't be compared to anything.
        print(f"Receptionist model: {llm.MODEL}   Judge: {judge.JUDGE_MODEL}")
        if llm.MODEL == judge.JUDGE_MODEL:
            print("  Note: the judge is grading its own model. Consider "
                  "JUDGE_MODEL=<a different model> (then re-run judge_test.py).")

    rows = []
    total = sum(len(TESTS.get(s, [])) + len(HARD.get(s, [])) for s in slugs)
    with progress.bar(total, unit="question") as bar:
        for slug in slugs:
            score, failures = evaluate(slug, ask_llm=ask_llm, bar=bar)
            rows.append((slug, score, failures))

    def cell(hits, total):
        return f"{hits}/{total} {percent(hits, total)}" if total else "—"

    print(f"\n{'=' * 78}")
    print(f"  {'business':<26} {'retrieval':>11} {'answer':>11}"
          f" {'hard retr':>11} {'hard ans':>11}")
    print(f"  {'-' * 26} {'-' * 11} {'-' * 11} {'-' * 11} {'-' * 11}")

    totals = {k: 0 for k in ("r_hits", "r_total", "a_hits", "a_total",
                             "hr_hits", "hr_total", "ha_hits", "ha_total")}
    for slug, score, _ in rows:
        for k in totals:
            totals[k] += score[k]
        print(f"  {slug:<26} {cell(score['r_hits'], score['r_total']):>11}"
              f" {cell(score['a_hits'], score['a_total']):>11}"
              f" {cell(score['hr_hits'], score['hr_total']):>11}"
              f" {cell(score['ha_hits'], score['ha_total']):>11}")
    if len(rows) > 1:
        print(f"  {'-' * 26} {'-' * 11} {'-' * 11} {'-' * 11} {'-' * 11}")
        print(f"  {'all':<26} {cell(totals['r_hits'], totals['r_total']):>11}"
              f" {cell(totals['a_hits'], totals['a_total']):>11}"
              f" {cell(totals['hr_hits'], totals['hr_total']):>11}"
              f" {cell(totals['ha_hits'], totals['ha_total']):>11}")
    print(f"{'=' * 78}")
    print("  core = the regression guard, saturated by design.")
    print("  hard = vocabulary mismatches, two-hop answers, traps. The column")
    print("         that moves when retrieval actually changes.")

    # Everything that failed, gathered in one place. A score tells you
    # whether it got worse; this tells you what to go and look at.
    every_failure = [f for row in rows for f in row[2]]
    if every_failure:
        print(f"\n{len(every_failure)} to look at:\n")
        for question, verdict, expected, reply in every_failure:
            print(f"  · {question}")
            print(f"    retrieval: {verdict}")
            if isinstance(expected, str) and "\n    judge:" in expected:
                print(f"    rubric:    {expected}")
            elif expected is not None:
                print(f"    wanted:    {expected!r}")
            if reply:
                # The whole reply, indented. A cut-off reply is how a correct
                # answer got read as a failure: the part that mattered was in
                # the second paragraph.
                said = reply.replace("\n", "\n               ")
                print(f"    said:      {said}")
            print()

    if ask_llm:
        summary = turn_cost_summary()
        if summary:
            print(f"Run cost: {summary}  [{llm.MODEL}]")
        if llm.temperature_dropped:
            print(f"  {llm.MODEL} rejects temperature, so these replies weren't "
                  f"pinned. Expect more run-to-run variation than with Haiku.")
        judge_summary = judge.cost_summary()
        if judge_summary:
            print(judge_summary)
        if judge.errors:
            # Scored as FAIL so a paid run isn't lost, but a failure with no
            # judge behind it isn't a finding about the receptionist.
            print(f"\n  WARNING: {len(judge.errors)} judge call(s) failed and "
                  f"were scored FAIL. The rubric rows in this table are not "
                  f"valid. First error:\n    {judge.errors[0]}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
