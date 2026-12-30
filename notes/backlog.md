# Backlog

Open work, as of 2026-10-20. Done items are removed; their history is in
`git log` and `notes/conversation_defects.md`.

## Now

- **Demo feedback round.** Testers use "Send feedback" (demo chat page) or
  "Help & feedback" (portal); messages land in the operator's Support inbox.
  Feedback is saved whether or not email works.

## Spend caps per business (2026-11-04)

Design in `spend_caps_task.md`; record and costs in `notes/spend_caps.md`.
Every model call goes through one wrapper into a `usage_ledger`; each
business has a monthly budget (hard) and an alert (soft); over budget, the
customer is given the phone number, never an empty reply. Left for Casey,
in the Claude Console (not code): workspaces for production, demo and
evals, a key each, a spend limit and notification on each, and auto-reload
or a low-balance alert (steps in `notes/spend_caps.md`).

## Costs money (decided 2026-10-24: later)

- **Email on Render.** The SMTP settings are on Render (`SMTP_HOST`
  smtp.gmail.com, `SMTP_PORT` 587, `SMTP_USER`, `SMTP_PASSWORD` a Gmail app
  password, `SUPPORT_ALERT_EMAIL`), but nothing is sent: a reset request
  logged `Password reset email failed: OSError` (2026-10-24 19:32). Render's
  free web services block outbound ports 25, 465 and 587 (Render changelog,
  2026-09). So reset emails and support alerts don't go out. Two ways:
  - a paid Render instance (the lowest is $25/month as of 2026-10-24): SMTP
    works with no code change, and it's what persistence needs anyway
    (Render's disks are paid only);
  - an email API over https (Brevo, Mailjet, Resend...): free tiers, a code
    change in `support.send_mail`; check each one's sender rules (some need
    a domain of our own).
- Update 2026-12-17: the service is on Starter now (for the disk), so the
  port block should be gone; untested. Sending as answerwick.com (Postmark
  or Resend) is in `notes/go_live.md` step 3.

## Model upgrade (done 2026-10-22)

Receptionist on Claude Haiku 5.5 (a tenth of Haiku 4.5's price), judge on
Claude Sonnet 5.5. Final, Sonnet 5.5 judging: journeys 54/55 x3, rag_eval
--all 154/156, owner assistant 26/29 x3, judge_test 34/34 twice. Both
leftovers closed 2026-10-25: the Crosstown tray after closing was a real
bug (an explicit "11pm" parsed as 11:00; `llm.stated_time`), and the owner
assistant's support offer after "publish it yourself, make it 24/7" didn't
recur (5/5 clean, assistant_eval).

## Answer quality

Measured 2026-10-24, 10 runs each, every reply read: the blocked-Sunday
hours slips (Sunrise) and the noon tray (Crosstown) didn't recur, 0/10
each; if one comes back, the journeys are "opening hours: a day the owner
blocked off" and "a tray's order-by time isn't taken back". Belmont's
balayage deposit was hedged 9/10 because the knowledge base didn't say
balayage counts as colour; the seed now does, 10/10 plain.

Owner assistant 29/29 x3 (2026-11-04). One flake left in "closing time in
a section (Crosstown)", about 1 run in 8: it doesn't read Hours and Busy
Times, so it asks whether to *add* the 8:45 last-orders line instead of
changing the 9:45 one. A prompt line ("never guess what a section says:
read it first") didn't move it (1/9 with, 2/12 without), so it wasn't kept.


## Config structure (YAML review, 2026-10-23)

Keep YAML; fix how facts spread across it. Done: opening hours have one
copy (the weekly table; owners edit it on Settings), and each service has
a fixed key, so a rename keeps its links (services.py), and what every
business is told lives once in config/defaults.yaml, and seed_check.py
lists and resets local drift, and config_check.py says what's wrong with a
config in words (startup log, the operator's Businesses page, and
config_check_test.py holds every shipped YAML to none; 2026-10-23). Next:
- ~~**Persistence on Render**~~ Done 2026-12-17: Starter instance, a 1 GB
  disk at /var/data, `DATA_DIR=/var/data`, daily snapshots. Casey checked
  an edit to Bob's knowledge base survived a deploy (`notes/go_live.md`).


## Uploads

- Keep original uploaded files (plan in `notes/photo_import.md`).
- A scheduled "your website's menu changed" re-check.
- `quote_total`, only if price answers start failing.

## Testing

- Journeys exist for a booking to confirmation, a question mid-booking and a
  correction at the read-back at each business (the day, the time, both,
  the size, the quantity: 15/15 on 2026-10-24, nothing to fix), Ridgeline
  business days, and holidays.

## Security review (before wider use)

The first pass is `notes/security.md` (8 fixes, `security_test.py`). Next:

- **Prompt injection:** round 2 done (`notes/security.md` section 9: 14
  attacks measured, the one that got through fixed). Worth a round 3 when
  real SMS goes live (texts arrive with no page around them) and if the
  owner assistant gains tools beyond drafts.
- **Abuse and cost:** pushed 2026-10-24 (`notes/security.md`, "one visitor,
  many demos"): chat, demo starts and the upload routes' budget checks
  hold; one visitor rotating demos could spend everyone's $5 day, so each
  visitor now has $1 a day (`VISITOR_DAILY_BUDGET`). Left: preview, the
  contradiction check and uploads are still limited per demo, not per
  visitor; the dollar caps bound them.
- **Secrets:** a real secrets story (`notes/security.md`, "Still to do"); the
  SMTP app password lives only in Render's environment.
- **Dependencies:** `pip-audit` before each deploy that changes requirements
  (round 2 done 2026-10-23: 101 advisories, all fixed but chromadb's five
  server-only ones).
- **Twilio, when it goes live:** test webhook signature validation. It
  checks the signature against `request.url`, which on Render is http
  (the https ends at Render's proxy; see "Links in emails were http" in
  `notes/security.md`), while Twilio signs the https address: expect every
  real text to be rejected until the check uses the public https URL.

## Many visitors at once (2026-10-20)

Data doesn't cross between demos (`tenancy_test.py`, `demo_test.py`). What
visitors do share:

- **Four threads: done.** Render's Start Command has `--threads 4`
  (confirmed 2026-10-24; it matches the Procfile, which Render doesn't
  read). Measured live that day: one message alone 1.8-3.3 s; four sent at
  once 3.1-4.3 s each, not the one-at-a-time staircase measured locally
  with one sync worker (2.2, 3.9, 5.9, 7.6 s). The code is ready for
  threads (`threads_test.py`): rate limits, SQLite writes and one message
  in flight per chat page checked. Locally on macOS, `--preload` workers
  segfault on the first outbound call unless run with
  `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES no_proxy='*'`; Render (Linux)
  doesn't need this.

Decided, 2026-10-20: the per-IP limits (3 demo starts a minute from one
Wi-Fi) and the 50-demo ceiling are fine as they are.

## Bigger features

- **Website demo builder** (planned 2026-11-25): a prospect's website
  becomes a reviewed, unlisted demo shared by link. Plan and phases in
  `notes/website_demo_builder.md`; Miller is the baseline. Phases 1-4 done
  (crawl, draft, `/demo/b/<slug>`, Dragon House with a picture menu).
  Follow-ups: `rag.py`'s CLI loads `.env` after reading the Voyage key;
  ASK OWNER adds booking questions for businesses with no bookings.

- **Real Twilio texting:** `notify.py`'s SMS branch becomes a real sender
  (needs texting consent at booking); a phone number recognises returning
  customers ("Booking under Casey again?").
- **A call-back number for every business:** only Miller asks for one
  (`booking.ask_phone`, 2026-12-29). The others have a name and a web id for
  a web booking, so the owner can't ring about it.
- **A booking email lost to a restart:** it's sent in the background, so a
  deploy in that moment leaves it "Not confirmed as sent" on the
  appointment, and nothing tries again.
- **Customer self-service cancellation:** blocked on how a web customer
  proves who they are.
