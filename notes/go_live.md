# Going live: Answerwick on its own domain, with data that survives

Steps for the operator (Casey), in order. Started 2026-12-15, after
answerwick.com was registered at Cloudflare. Plan doc:
https://claude.ai/artifact/RR8M9VkRhbTk8vRZBjzP9q

## 1. Persistence: a Render disk (about $7.25/month)

**Done 2026-12-17.** Starter instance, build command `pip install -r
requirements.txt`, disk `disk` at /var/data (1 GB), `DATA_DIR=/var/data`,
snapshots every 24 hours. Checked by Casey: a wording change to Bob's
Plumbing's knowledge base was still there after a deploy.

Until this is done, every deploy wipes the database: owners' edits, demo
feedback and the usage ledger. The code is ready (`paths.py`, `DATA_DIR`).

The service is `SimonAI` (srv-d9nme7u417fc73dmr0gg), plan **free**,
auto-deploy on every push to `main`. In the Render dashboard, in this order:

1. **Settings → Instance Type:** Free → **Starter** ($7/month, 512 MB, the
   same memory as Free). Free services can't have disks. Paid instances can
   also send email on port 587, which Free blocks (backlog: "Email on Render").
2. **Settings → Build Command:** change it to just
   `pip install -r requirements.txt`. It now also runs `bootstrap()`, which
   is redundant (the server runs it at start, `app.py` module scope) and
   would now FAIL the build: disks are attached only when the app runs, not
   while it builds, so `DATA_DIR` points at a folder that isn't there yet
   and `paths.py` refuses to start, as designed.
3. **Disks → Add Disk:** name `data`, mount path `/var/data`, size 1 GB
   ($0.25/month). The database is a few MB; the search index a few tens.
4. **Environment → add** `DATA_DIR=/var/data`.
5. Save; Render redeploys. The first boot finds an empty disk and builds
   everything from the seed files, exactly as every deploy does today.
6. Check: log in to the portal, change something small, push any commit
   (or Manual Deploy), and see the change is still there.

What changes for us afterwards: the live database is no longer rebuilt
from `documents/` and `config/` on every deploy. A new seed business is
still added (seeding is idempotent), but an edit to an existing seed
document reaches the live site only through the portal or by resetting
that business. Back the disk up: Render takes daily snapshots of disks;
check they're on.

Notes: a service with a disk can't run more than one instance, and each
deploy has a few seconds of downtime (the old instance stops before the new
one starts, so they don't share the disk).

## 2. The domain: answerwick.com → Render

**Done 2026-12-17.** Render custom domains `answerwick.com` and
`www.answerwick.com`; in Cloudflare, two CNAMEs (`@` and `www`) to
`simonai-q92o.onrender.com`, DNS only (grey cloud). Checked:
https://answerwick.com/version answers with a valid certificate, `www`
redirects (301) to `answerwick.com`, and the onrender.com address still
works. Links the app writes take the visitor's host (`links.public_url`),
so they say answerwick.com with no code change.

1. Render → the service → **Settings → Custom Domains → Add**:
   `answerwick.com`, then `www.answerwick.com`. Render shows the DNS records
   it wants.
2. Cloudflare → answerwick.com → **DNS → Records**: add what Render showed,
   usually
   - `CNAME` `www` → `simonai-q92o.onrender.com`, and
   - for the bare `answerwick.com`, Cloudflare's CNAME flattening (a `CNAME`
     on `@` to the same target) or the `A` record Render gives.
   Set each record to **DNS only** (grey cloud) at first, so Render can
   issue its certificate; it can be switched to proxied later.
3. Wait for Render to show both as **Verified** with a certificate.
4. `https://answerwick.com/version` should show the deployed commit.

The `onrender.com` address keeps working; links already sent (demo links)
don't break.

## 3. Email on answerwick.com

Two separate things:

- **Receiving** (casey@answerwick.com, support@answerwick.com):
  Cloudflare **Email Routing** is free and forwards to an existing inbox.
  Enough to start. A real mailbox (Google Workspace, Zoho) later.
- **Sending** (password resets, support alerts): an email service that
  sends as answerwick.com, e.g. Postmark or Resend. Both offer SMTP, so the
  app needs no code change: set `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`,
  `SMTP_PASSWORD` on Render to the service's values, and add the DNS
  records it asks for (SPF, DKIM) in Cloudflare so mail isn't marked spam.
  Needs the Starter instance (free blocks port 587).

## 4. Stripe (test mode first; live after the LLC)

Built: see notes/billing.md for how it works and the setup steps. Test mode needs only a Stripe
account; no business details, no real money. Going live later needs the
LLC's details, EIN and bank account. Keys go in `.env` locally and in
Render's Environment, never in the repo: `STRIPE_SECRET_KEY`,
`STRIPE_WEBHOOK_SECRET`.

## Putting the chat on a client's website

1. Portal → the business → Settings → Set up the website chat. Check the
   website's address, turn it on, Save, and use "Try it on a blank page".
2. Copy the line. On WordPress with the WPCode plugin: Code Snippets → Add
   Snippet → Add Custom Snippet → HTML Snippet, paste, Location → Global →
   Site Wide Footer, Save Snippet, switch it to Active (wpcode.com's guide,
   read 2026-12-29). It needs someone who can add plugins to that site.
3. Clear the site's cache if it has one, then look at a few pages, on a
   phone too. No button: the browser's console says if the website isn't on
   the list.
4. To take it away, turn it off in the portal: gone within five minutes.

Miller is still a prospect demo in `demo.py`, so its portal says "Unofficial
demo … Not affiliated". Take that off once they say yes.
