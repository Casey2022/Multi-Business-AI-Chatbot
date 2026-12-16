# Billing: what each business pays, through Stripe

Built 2026-12-15 (`billing.py`, `admin/billing_routes.py`, `billing_test.py`).
Decisions behind it are in the plan doc and go-to-market notes: done-for-you
installs, Miller as a free or discounted pilot, a price set per business by
the operator, and a $1 real charge to test the whole path.

## How it works

1. **Terms** (operator, Billing in the top bar, or a business's Billing
   page): a monthly price (any amount from $0.50, Stripe's smallest
   charge) and, optionally, the **first bill** date. Before it the service
   is free (Stripe's "trial"); empty means billed at sign-up. Stripe needs
   that date at least 48 hours away, so a closer date is said as "billed
   at sign-up", in words, never silently.
2. **Set up billing** (the owner, or the operator sitting with them): our
   server asks Stripe for a checkout page with this business's price and
   free period, and sends the browser there. Stripe's page takes the card;
   we never see it. The owner's login email goes along for receipts.
3. **Stripe's webhook** (`POST /stripe/webhook`) tells us what happened:
   sign-up, each payment, each failure, cancellation. It is the only thing
   that writes Stripe's side of the `billing` row, and only after Stripe's
   signature checks out (`STRIPE_WEBHOOK_SECRET`).
4. **Manage billing** opens Stripe's customer portal: card, invoices,
   cancel.

Rules:
- A changed price applies from the next bill (no proration).
- A new first-bill date during a free period moves the free period (it must
  stay at least ~3 days away; ending a free period early is done in
  Stripe's dashboard, on purpose).
- A failed payment is flagged on the Billing pages and never switches the
  assistant off by itself.
- Demo businesses have no billing.

## Setting it up (test mode: no LLC needed, no real money)

1. Create a Stripe account at stripe.com. Stay in **test mode** (the
   toggle in the dashboard). Choose the latest API version if asked.
2. **Developers → API keys:** copy the test **secret key** (`sk_test_...`)
   into `.env` locally and into Render's Environment as
   `STRIPE_SECRET_KEY`. Never commit it.
3. **Settings → Billing → Customer portal:** press Save once (test mode
   needs a saved portal configuration before "Manage billing" works). Turn
   on: update payment method, view invoices, cancel subscription.
4. **Webhook, for the live site:** Developers → Webhooks → Add endpoint:
   `https://answerwick.com/stripe/webhook` (or the onrender.com address
   until the domain is connected), with these events:
   `checkout.session.completed`, `customer.subscription.created`,
   `customer.subscription.updated`, `customer.subscription.deleted`,
   `invoice.paid`, `invoice.payment_failed`. Copy its **signing secret**
   (`whsec_...`) into Render as `STRIPE_WEBHOOK_SECRET`.
5. **Webhook, on this Mac:** install the Stripe CLI, then
   `stripe listen --forward-to localhost:5001/stripe/webhook`. It prints a
   `whsec_...` for local use: put that in `.env` as STRIPE_WEBHOOK_SECRET.
6. Try it: Billing → set Bob's Plumbing to $1 → its Billing page → Set up
   billing → test card 4242 4242 4242 4242, any future date, any CVC. Back
   on the page, the status says Paying and the last payment $1.00.

## Going live (after the LLC)

Activate the Stripe account with the LLC's details, EIN and bank account;
switch the dashboard to live mode; repeat steps 2–4 with the live key and a
live webhook endpoint. The Billing pages stop saying "Test mode". Then
Miller's $1 is a real charge, refunded or kept as Casey decides.

## What isn't built yet

- An invoice email from us (Stripe sends receipts itself when "Email
  customers about successful payments" is on in its settings).
- Coupons and promotion codes (Stripe has them; the per-business price
  covers the pilot).
- Turning the assistant off for non-payment (deliberately manual).
