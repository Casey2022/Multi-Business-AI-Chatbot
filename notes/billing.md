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
- The operator is told (Support inbox, and email) when a payment fails, a
  customer cancels, changes their mind, or their plan ends, and when Stripe
  stops retrying a bill. Once per bill or cancellation, however many events
  Stripe sends. A new sign-up or a payment that went through isn't an alert.
- Answerwick is the seller. Stripe's **Managed Payments** (Stripe as
  merchant of record: it handles sales tax and disputes, for 3.5% on top
  of the usual fees) is on by default for new accounts; `checkout_params`
  turns it off for every checkout. So sales tax is ours to sort out:
  see "Going live".

## Setting it up (test mode: no LLC needed, no real money)

1. Create a Stripe account at stripe.com. Stay in the **sandbox**
   (Stripe's test mode; account name, top left → Create sandbox).
2. **Developers → API keys:** copy the test **secret key** (`sk_test_...`)
   into `.env` locally and into Render's Environment as
   `STRIPE_SECRET_KEY`. Never commit it.
3. **Settings → Billing → Customer portal:** press Save once (test mode
   needs a saved portal configuration before "Manage billing" works). Turn
   on: update payment method, view invoices, cancel subscription.
4. **Webhook, for the live site:** Webhooks → Add destination: your
   account, payload style **Snapshot** (not "Thin": the code reads the
   whole object from the event), API version `2026-11-18.endive`, URL
   `https://answerwick.com/stripe/webhook`, with these events:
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

## Sales tax

Prices are **plus tax** (decided 2026-12-29). Nothing is collected until
`STRIPE_TAX=on` is set; then Stripe works it out from the billing address,
which checkout asks for.

New York taxes software used over the internet, by where the customer uses
it, so a Rochester customer's plan is likely taxable. Collecting the tax, or
making a taxable sale, needs a Certificate of Authority first: apply through
New York Business Express at least 20 days ahead; penalties up to $10,000.
A change of legal form needs a new certificate, so probably again after the
LLC. Confirm with an accountant. (tax.ny.gov, read 2026-12-29)

Then, in this order: in Stripe, Tax → finish the settings and add the New
York registration; set `STRIPE_TAX=on`; sign up a test business and check
the tax line. With no registration, Stripe adds $0 and says nothing. A plan
signed up before the switch isn't taxed by it: turn on "Collect tax
automatically" for that subscription in Stripe. Not tried in the sandbox yet.

## Going live (not waiting for the LLC, decided 2026-12-29)

After the certificate. Activate the Stripe account as a sole proprietor;
switch the dashboard to live mode; repeat steps 2–4 with the live key and a
live webhook endpoint. The Billing pages stop saying "Test mode". Then
Miller's $1 is a real charge, refunded or kept as Casey decides.

Sandbox customer ids don't exist in live mode: Bob's and Belmont have some
from the tests, so don't sign Miller up in test mode, and clear those two
before using them live.

## What isn't built yet

- An invoice email from us (Stripe sends receipts itself when "Email
  customers about successful payments" is on in its settings).
- Coupons and promotion codes (Stripe has them; the per-business price
  covers the pilot).
- Turning the assistant off for non-payment (deliberately manual).
