# Website demo builder: plan (2026-11-25)

A prospect's own website becomes a working Simon Says demo: their name,
their services, their prices, answering the way it would on their site.
Anyone with the link can play with it; only Casey can make one.

Status: phases 1 (crawler) and 2 (drafting) done 2026-11-25; phase 3
(unlisted demo links) and phase 4 (a second business, Dragon House) done
2026-11-27. Phases 5 and 6 stay "maybe".

## Website mockup (2026-11-28): our chat on "their" website

Casey's ask: a prospect should see their own website with the chat already
on it. Built as pictures, not a copy: `site_shots.py <slug>` takes
full-page pictures (desktop 1280 wide and phone) of the crawled pages
through the Chrome on this Mac (Playwright, local only), removing cookie
banners and anything else pinned over the page. `/demo/site/<slug>` shows
them, a tab per page, with the chat widget (`static/widget.js`) open over
them; the widget's panel frames `/chat/<slug>/embed`, the only page that
may be framed, and only by our own pages. "Try it" on `/demo/b/<slug>`
lands there when the pictures exist (Miller has none: the chat page, as
before). Unlisted, noindex, and a bar saying it's an unofficial picture
whose links don't work.

Why pictures: a copy of their HTML breaks on their scripts and hosts, and
a working copy of a real business's site at our address is close to what
a phishing page is. A picture looks the same in a pitch, and can't pass
for the site.

**Not deployed yet:** `demo_sites/` is gitignored. The repo is public, and
Dragon House's footer says "Do not copy any content (including images)
without our consent". Committing the pictures publishes them on GitHub.
Until that's decided, `/demo/site/` 404s on Render and works on this Mac.

Checked in the browser (desktop and phone): the menu question "a quart of
wonton soup and a pint of beef fried rice" got $12.95 in the widget over
the menu page. `demo_site_test.py` 36 checks; 10 guards mutation-tested.

## Phase 4 results (2026-11-27): Dragon House Chinese Restaurant

dragonhousechinesepenfield.com, a hibu site: two pages of text (a phone
number, "Serving all of Penfield, NY", "carryout or delivery") and the
whole dinner menu as two pictures. No hours, street address, allergens or
policies anywhere.

**Measured first:** the phase 2 builder drafted 1 phone, 0 addresses,
**0 prices** (3¢). A restaurant demo that can't quote its menu isn't worth
sending, and a menu posted as pictures is common on small restaurants'
sites, so the pipeline learned to read them:

- `site_crawl.py` fetches a page's pictures whose file name or alt text
  says menu, price, specials, catering or takeout (not the logo, not
  hidden ones, not inside a private link), up to 8, from the site builder's
  image host too, through `web_import.fetch`'s address checks; robots.txt
  for those on the site. Saved to `builds/<slug>/pictures/`.
- `site_builder.py` reads each picture once with Sonnet 5.5 (3¢ for both
  here), saved beside it as `<sha256>.txt` and reused. A tall picture
  (563 x 3682) is cut into slices at blank rows first: sent whole, the API
  shrinks it to 1568 px tall and the small print with it.
- The reading becomes a page, and a menu call of its own lists every item
  with the line(s) it comes from. Code keeps an item only if its lines are
  in the reading, its name is on them, every price is on them, and its
  column label (Pt., Qt.) is printed above it. A line with fewer prices
  than columns (Lobster Fried Rice, quart only) is kept and flagged:
  which column was read from the layout. A legend ("* - Hot and Spicy")
  becomes a note on the marked items.
- Each menu heading becomes a knowledge-base section written by code (its
  dish names as topics); the prices reach it from `menu:` as generated
  lines, the only copy. The knowledge-base call is sent the website's text
  only: given the pictures too, it wrote "Soups" beside "Soup".
- Code-written aliases: "beef w. broccoli" is also "beef with broccoli",
  "moo shi beef (w. 4 pancakes)" also "moo shi beef" (`menu.find_item`
  needs every word of a name).

**Accuracy:** checked by eye against all six slices: every dish and price
read correctly, the menu's own spellings kept ("Hung Shao Gal Kew",
"Pecking Duck"). 117 priced lines in the reading, 117 menu items, 135
prices, each on its quoted line.

**Time and cost, URL to installed demo:**

| Step | Time | Cost |
|---|---|---|
| Crawl + read pictures + draft (`site_crawl.py`, `site_builder.py`) | 95 s | 22¢ |
| Review (REVIEW.md, compare flagged prices with the picture) | ~15 min by hand | — |
| Install (copy 2 files, seed + `TEMPLATES` entries, guardrails snapshot, import, ingest) | ~5 min | — |
| Eval rows + journeys from the ASK OWNER list, run ×3 | ~10 min to write | see below |

Review edits: **8**. Six one-price items printed in the Qt. column were
drafted as "regular" (now "quart"); the service area "Serving all of
Penfield, NY" became "Penfield, NY"; and Crosstown's allergen and
order-change guardrails were added (the builder writes only the shared
rules, and a restaurant needs those two). Wall clock for this phase was about
3.5 hours, nearly all of it building and testing picture reading; the next
picture-menu restaurant is the per-business rows above.

**Found on the way:**
- Every reply crashed (`KeyError: 'address'` in `llm.build_system_prompt`)
  for a business with no address. Now "Address: not stated (give the phone
  number)", as hours already were; `hours_test.py` holds it.
- `defaults_test.py` expected exactly 6 businesses; it now compares with
  `seed_businesses.BUSINESSES`.
- `python3 rag.py <config>` reads `VOYAGE_API_KEY` at import, before its
  `__main__` loads `.env`, so run alone it builds a 384-dimension local
  collection the app can't query. Ingested with `.env` loaded first; the
  ordering in `rag.py` is left as it was (a follow-up).
- The ASK OWNER list always adds booking questions (time zone, notice,
  cancellation); for a takeout restaurant with no bookings they're noise.

**Evals** (Haiku 5.5 receptionist):
- `rag_eval.py dragon_house` ×3: retrieval 10/10, answers 14/14 every run,
  including "how much is a whole peking duck" (printed "Pecking Duck") and
  the four questions the website can't answer (hours, address, allergens,
  sushi), each declined with the phone number.
- `journey_eval.py "Dragon House"` ×3: 6/6 clean every run (an order's
  total by `menu_price`, "beef with broccoli" by its alias, quart-only
  lobster fried rice, no hours, no address, a peanut allergy). The first
  run failed 3 of them on regexes that matched right replies ("I can't say
  whether we're open right now", "I can't tell you it's safe"); the check
  was wrong, and three rubrics (`rubrics.DRAGON_*`) now judge the meaning,
  each confirmed to pass the real reply and fail a bad one.
- Whole `journey_eval.py` once (llm.py changed): 94/96; the two failures
  (Ridgeline, Sunrise) passed 3/3 when re-run and their prompts are
  byte-identical, so model variance. `run_tests.py`: 3258 passed.

## Phase 3 results (2026-11-27)

Miller is shareable as `/demo/b/miller_funeral` once pushed, and isn't on
`/demo`.

- `demo.TEMPLATES` entries take `listed: False` and `site:`. `catalogue()`
  skips unlisted ones; `demo.unlisted(slug)` is the link page's lookup;
  `demo.prospect_of(business)` says whether a business is a prospect demo
  or a visitor's copy of one (by `demo_of`), naming the template, so a
  renamed copy still names the real business.
- `GET /demo/b/<slug>` is the picker page with one card and prospect
  wording. A listed or unknown slug gets the same 404 body, so the address
  can't be used to find out which businesses exist. Starting goes through
  the ordinary `POST /demo/start`; a rate-limit or ceiling error returns to
  the link page, not the picker that doesn't show it.
- Every page of a prospect demo (link page, chat, text, portal, and the
  real `/chat/miller_funeral`) carries "Unofficial demo built from <site>'s
  public pages by Simon Says. Not affiliated with <name>." (one partial,
  `templates/_prospect_note.html`) and a noindex meta tag; the link, chat
  and text pages also send `X-Robots-Tag: noindex, nofollow`. A cleared
  copy's "Start a new one" goes back to the link page.
- **Found on the way:** `clone_template` accepted any slug in the
  database, so posting a real client's slug to `/demo/start` copied their
  settings and knowledge base into a stranger's sandbox. Now only slugs in
  `TEMPLATES` can be cloned.
- `demo_prospect_test.py`, 40 checks; 8 guards mutation-tested (picker,
  404 for listed, templates only, template's name, header, meta, portal
  line, error return), all caught.
- If a prospect becomes a client: take its `TEMPLATES` entry out.

## Phase 2 results (2026-11-25)

`python3 site_builder.py miller_funeral` drafts from `pages.json` in two
Sonnet 5.5 calls (sections, then facts; the pages block is cached), 11-19
cents, and writes `builds/<slug>/draft/` (config + knowledge base),
`REVIEW.md` and `draft.json`. Nothing goes into `config/` or `documents/`.

`builder_eval.py miller_funeral --repeat=3`, final version: 3/3 pass the
hard checks (every kept fact's quotes on the site with its numbers, no
invented hours or policies, config not broken); each run found 2/2 phones,
2/2 addresses, 14/14 prices, 8-9 of the 11 hand-built sections. Missing
every time: "If Someone Has Just Died" (urgent rules are written by hand:
REVIEW.md says so for a sensitive business) and "Obituaries" (never read,
on purpose). The owner-question overlap (1-2 of 8) is a rough word-overlap
measure; read the lists side by side.

What the live runs taught, each now a test in `site_builder_test.py`:
- **A real quote can back a fact it barely touches.** "Cary LaForce is the
  Office Administrator" quoted only "Office Administrator"; four staff
  names rode on a quote naming one. Facts now take up to four quotes, and
  code requires every name in them (the business's own name excepted) and
  half the fact's other words.
- **Price tables pair by layout.** "Price $2,900 $4,620 $5,205" proves the
  prices, not which package each belongs to. Such prices are kept and
  listed under "Check these prices against the page", including when the
  name and the price come from two different quotes (the model's first
  answer to "you may send several quotes").
- **A bare amount** ("$1,395") counts for a price only on the same page as
  its name quote; run 2 had lost five cremation prices to the length rule.
- **Phones and addresses reach the files from code** (a Contact and
  Locations section): the second number was in draft.json but nowhere a
  customer could hear it. A location label is kept only if its quote says it.
- **Dot leaders aren't ellipses.** Rejecting "..." also rejected every
  price list.
- The eval was wrong twice (prices written as words weren't counted; ASK
  OWNER lines wrapping over two lines were cut): fixed in the eval.

Left for review, not code: a stale COVID/FEMA notice drafted as "Pricing
information" (its quote is real; only a person can call it out of date),
and "Winton Road So." vs "South" (abbreviations fail the name check).

## Phase 1 results (2026-11-25)

`python3 site_crawl.py https://millerfuneralandcremationservices.com
--slug=miller_funeral` reads 20 pages in about 50s (robots.txt has rules;
1s pause). Prices, services, contact, locations and planning come first;
the 20-page budget runs out on urns, resources and a grief article.

What the real site taught, each now a test in `site_crawl_test.py`:
- **Obituaries are private people.** Individual obituaries are links from
  the home page, and the home page's "Recent Obituaries" box lists names
  and death dates. Obituary, tribute and guestbook pages are never
  followed, and the text of any link to one is dropped from the page.
  Nobody's name or death reaches pages.json.
- **Search-form results** (`?first_name=&maiden=&…`) are one page under
  many addresses; links whose query is mostly blank aren't followed.
- **"privacy-policy" scored like a policy page** ("polic" +5, "privacy"
  −5); privacy now weighs −10.
- `fetch` follows redirects itself, so a redirect off the site was
  fetched before being thrown away; the crawler's opener now refuses
  another site's host before any request.
- `/services` redirects to a page already read: listed as skipped.

For phase 2: the 30,000-character `/staff` page is mostly biographies
(cap or skip?), and `/covid-notification` is stale. Drafting should treat
those as low-value, not as current policy.

---

## The idea in one picture

Today, making Miller Funeral took two days by hand (site read 2026-11-02,
config committed 2026-11-04): read the website, write the knowledge base,
write the YAML, mark every gap **ASK OWNER**, test. The builder does the
first 80% of that in a few minutes and hands Casey a draft to check, the way
a junior paralegal drafts and the lawyer signs.

```
 their website ──► crawl ──► draft ──► Casey reviews ──► commit + deploy ──► share link
   (public)      (≤20 pages) (files +   (fix, fill gaps,   (seed files,        /demo/b/<slug>
                              evidence)  run evals)          like Miller)       one copy per visitor
```

## Decisions (and why)

1. **Operator-only.** Cost isn't the reason: a build is roughly 5–30¢. The
   reasons are:
   - *Consent.* A public "paste any URL" lets a stranger stand up a bot that
     answers as a real business. For a funeral home, a wrong answer about
     what to do after a death is a harm, not just an embarrassment.
   - *Accuracy.* Websites rarely state hours properly, never state
     cancellation rules, and often lack prices. An unreviewed build either
     guesses (breaks "code settles facts") or has holes. And the person most
     likely to try a demo of their business is its owner, who notices the
     first wrong answer.
2. **The output is seed files, not database rows.** Render's disk is wiped
   on every deploy, so a demo built on the live site would vanish at the next
   push. The builder writes `config/<slug>.yaml`, `documents/<slug>/*.md`
   and a `seed_businesses.py` entry, the same as Miller. Review is a normal
   diff; the demo survives deploys; nothing new to secure on the live site.
   That's also why v1 is a **local command**, not an admin page.
3. **Every fact the model drafts carries a quote, and code checks the
   quote.** Same pattern as `contradictions.py`: the model must cite the
   page sentence it took each fact from, and code confirms that sentence is
   really in the crawled text. A fact without a verified quote becomes an
   ASK OWNER line, never a value.
4. **Gaps are a feature.** The ASK OWNER list ships with the demo as
   "questions your receptionist can't answer yet". That's the sales
   conversation.
5. **Unlisted, labelled demos.** A prospect demo isn't on the `/demo`
   picker, isn't indexed by search engines, and carries a banner saying it's
   an unofficial demo built from the business's public website.

## What gets built

### 1. Crawl: `site_crawl.py` (no model calls)

- Start at the URL Casey gives; follow links on the **same host only**.
  Prefer pages whose link text or path looks useful (menu, services,
  pricing, about, contact, hours, FAQ, policies, book); cap at 20 pages.
- Every fetch goes through `web_import.fetch` (SSRF guards, size and
  redirect limits) and `web_import.page_text` (hidden text dropped).
- Respect `robots.txt`; a polite pause between pages; one user agent that
  names the product (no personal details).
- Linked PDFs (menus, price lists) go through `photo_import.read_upload`
  as they do today.
- Output: `builds/<slug>/pages.json` (gitignored): URL, title, text, how
  it was read. Everything downstream works from this file, so drafting can
  be re-run without re-crawling.
- A page that's mostly script (some Wix sites) is reported by name, with
  the existing advice to screenshot it instead.

### 2. Draft: `site_builder.py <url> [--slug]`

Sonnet 5.5, `purpose="site_builder"` in the usage ledger, one call per
part so each prompt stays small and each part can be checked on its own:

| Part | Becomes | From the website, if stated |
|---|---|---|
| Identity | `business:` | name, phone(s), address(es), service area |
| Services | `services:`, a knowledge-base section each | what they do, what's included |
| Prices | `menu:` (the only place prices live) | items and prices, verbatim |
| Hours | `calendar.scheduling.business_hours` | a weekly table only if every day is stated; otherwise no table and an ASK OWNER |
| Policies | `policies.cancellation`, `booking.notice` | only if stated; almost always ASK OWNER |
| FAQ, about, locations | knowledge-base sections | as written, without restating a fact owned by YAML (one source of truth) |
| Urgent paths | `rules:` candidates | e.g. "a death has just happened" → phone numbers first; flagged for Casey to decide, never auto-enabled |

Persona and guardrails come from `config/defaults.yaml` and a persona
picked from `config/personas.yaml` by business type; the model doesn't write
them.

Then, in code, with no model:
- each cited quote is found in `pages.json` (whitespace-normalised), or the
  fact is dropped to ASK OWNER;
- every number in a drafted value (price, phone, time) appears in its quote
  (the `photo_import.check_change` / `grounding.py` numbers check);
- `config_check.py` runs on the new YAML, and its problems go at the top of
  the review file.

Output: the seed files, plus `builds/<slug>/REVIEW.md`: the ASK OWNER
list, every fact with its quote and page, the `config_check` result, and
what was skipped and why.

### 3. Review (Casey, by hand)

Read `REVIEW.md`, fix the files, then the usual checks: `run_tests.py`,
a few `rag_eval.py <slug>` rows and journeys written from the ASK OWNER
list (each one should get "call us", never a guess). Commit as for any
business.

### 4. Share: unlisted demos

- `demo.py`: `TEMPLATES` entries get `listed` (default true). Prospect
  demos are `listed: false`: `catalogue()` skips them, and
  `clone_template` works on them unchanged.
- `app.py`: `GET /demo/b/<slug>` shows a one-card start page for that
  business only; `POST /demo/start` accepts it (same rate limit, same
  `MAX_LIVE`, same daily budget cap). Unknown or listed slugs 404, so the
  route can't be used to enumerate anything.
- `noindex` header and meta tag on those pages; banner on the chat and
  portal: "Unofficial demo built from <site>'s public pages by Simon Says.
  Not affiliated with <name>."
- Optional later: a per-demo expiry date in the YAML after which the link
  shows "this demo has ended".

## How we'll know it works (measure first)

Miller is the baseline: hand-built, reviewed, with evals.

1. **`builder_eval.py`** runs the builder on Miller's site and compares the
   draft with the hand-built config and documents:
   - facts found / missed / wrong (phones, addresses, each menu price,
     services);
   - ASK OWNER overlap with `miller_funeral_seed.md`;
   - **zero** drafted facts without a verified quote (hard fail);
   - **zero** hours or cancellation rules invented (hard fail).
2. Run the existing Miller `rag_eval.py` rows and journeys against the
   *drafted* business. Target: within a couple of rows of the hand-built
   one before Casey's review.
3. A second, different business (a salon or restaurant Casey hasn't built
   by hand): time from URL to shareable link, and count Casey's edits. The
   aim is under an hour.

Mutation-test the guards: break the quote check and the
no-invented-hours check on purpose, confirm `builder_eval` or a unit test
fails, restore.

## Phases

| # | What | Done when |
|---|---|---|
| 1 | `site_crawl.py` + tests (fixture HTML, robots, same-host, page cap) | crawls Miller's site into `pages.json`; `run_tests.py` exits 0 |
| 2 | `site_builder.py` + quote/number checks + `REVIEW.md` | `builder_eval.py` on Miller passes the two hard fails |
| 3 | Unlisted demos: `listed`, `/demo/b/<slug>`, noindex, banner | Miller shareable by link, absent from `/demo`; tests for 404s and the picker |
| 4 | Second business end to end | timed, edits counted, notes added here |
| 5 (maybe) | Admin page for the builder | only if building locally becomes the bottleneck; must still end in reviewed seed files |
| 6 (maybe) | Public self-serve | only if prospects ask; lands on a review screen, never a live bot; Turnstile + one build per visitor per day |

## Cost

Per build: crawl is free; drafting ~50–100k input tokens on Sonnet 5.5
across the parts, so cents to ~30¢. Embedding the new sections: negligible.
Playing with the demo afterwards costs what any demo costs and sits under
`budget.py`'s daily demo cap. Builds count toward the ledger under
`site_builder`, so `notes/spend_caps.md` numbers stay honest.

## Risks and open questions

- **Asking permission.** Is a labelled, unlisted demo of a real business,
  sent only to that business, OK without asking first? (Probably yes, the
  same as a mock-up in a sales email, but Casey decides; the banner and
  noindex keep it from passing as theirs.)
- **Instructions inside a website.** Page text is data. Hidden text is
  already stripped; the drafting prompt says the pages are content to quote,
  and the quote check means injected text can only become a fact if it is
  visibly on the page, where Casey's review sees it.
- **Script-built sites.** Some builders render text with JavaScript. v1
  reports those pages; a headless-browser reader is a later option, not v1.
- **Sensitive businesses** (funeral, medical, legal): the builder flags
  them in `REVIEW.md` so urgent-path rules get extra review.
- **Copying their words.** Knowledge-base sections should restate facts,
  not paste whole pages of marketing copy.

## Files

New: `site_crawl.py`, `site_builder.py`, `builder_eval.py`, their tests,
`builds/` (gitignored). Changed: `demo.py` (`listed`), `app.py`
(`/demo/b/<slug>`), demo templates (banner, noindex), `usage_test.py`
(knows `site_builder`), `.gitignore`, this note, `notes/backlog.md`.
