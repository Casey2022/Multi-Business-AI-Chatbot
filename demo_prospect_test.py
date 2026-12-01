#!/usr/bin/env python3
"""demo_prospect_test.py: prospect demos, shared by link and never listed.

Run it:  python3 demo_prospect_test.py

A prospect demo is a real business built from its public website
(notes/website_demo_builder.md, phase 3) and sent to that business as
/demo/b/<slug>. What has to hold:
  - it isn't on the /demo picker, and the link page answers only for an
    unlisted template: a listed or unknown slug is the same 404;
  - starting it is the ordinary /demo/start (same rate limit, ceiling),
    and an error brings the visitor back to the link page, not the picker
    that doesn't show it;
  - every page of it (link page, chat, text, portal) says it's an
    unofficial demo not affiliated with the business, and asks search
    engines to leave it out; a listed demo's pages don't;
  - /demo/start clones only the businesses in demo.TEMPLATES. Before
    2026-11-25 any slug in the database could be posted, copying a real
    client's settings and knowledge base into a stranger's sandbox.
"""

import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update(SECRET_KEY="t" * 64, COOKIE_SECURE="false",
                  ANTHROPIC_API_KEY="fake", VOYAGE_API_KEY="fake")

import db
db.DB_PATH = Path(tempfile.mkdtemp(prefix="demo_prospect_test_")) / "test.db"
import vector_boot
vector_boot.run_in_subprocess = lambda *a, **k: None

PASSED, FAILED = [], []
PROSPECT = "miller_funeral"
SITE = "millerfuneralandcremationservices.com"
BANNER = "Unofficial demo built from"
META = '<meta name="robots" content="noindex, nofollow">'


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          + (f"\n         {detail}" if detail and not condition else ""))


def heading(text):
    print(f"\n{text}\n{'-' * len(text)}")


def token(client, path):
    page = client.get(path).get_data(as_text=True)
    return re.search(r'name="_csrf_token" value="([^"]+)"', page).group(1)


def start(client, template, from_page):
    return client.post("/demo/start", data={"_csrf_token": token(client, from_page),
                                            "template": template})


def unindexed(response):
    """(header says noindex, page carries the meta tag)"""
    return ("noindex" in response.headers.get("X-Robots-Tag", ""),
            META in response.get_data(as_text=True))


def main():
    import app as app_module
    import demo
    import ratelimit
    ratelimit.DEMO_PER_MINUTE = ratelimit.DEMO_PER_HOUR = 1000
    # No website pictures (demo_site_test.py covers those): with Miller's on
    # this Mac, "Try it" went to the mockup and this file failed (2026-11-30).
    demo.SITES_DIR = tempfile.mkdtemp(prefix="no_sites_")
    app = app_module.app
    db.init_db()
    client = app.test_client()

    heading("demo.TEMPLATES")
    unlisted = [t for t in demo.TEMPLATES if not demo.is_listed(t)]
    check("Miller is a prospect demo (unlisted)", PROSPECT in [t["slug"] for t in unlisted])
    check("every prospect demo names the website it was built from",
          all(re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", t.get("site") or "") for t in unlisted),
          [t.get("site") for t in unlisted])
    import seed_businesses
    seeded = {b["slug"] for b in seed_businesses.BUSINESSES}
    check("every template is a seeded business (or it would vanish at a deploy)",
          all(t["slug"] in seeded for t in demo.TEMPLATES),
          [t["slug"] for t in demo.TEMPLATES if t["slug"] not in seeded])

    heading("the picker")
    shown = [t["slug"] for t in demo.catalogue()]
    check("the catalogue leaves the prospect out", PROSPECT not in shown, shown)
    check("…and still has the five listed businesses", len(shown) == 5, shown)
    page = client.get("/demo").get_data(as_text=True)
    check("/demo doesn't show it", "Miller" not in page and PROSPECT not in page)
    check("/demo is not marked noindex (it's the public front door)",
          unindexed(client.get("/demo")) == (False, False))

    heading("the link page, /demo/b/<slug>")
    r = client.get(f"/demo/b/{PROSPECT}")
    page = r.get_data(as_text=True)
    check("it opens", r.status_code == 200, r.status_code)
    check("names the business and the site it was built from",
          "Miller Funeral and Cremation Services" in page and SITE in page)
    check("says it's unofficial and not affiliated",
          BANNER in page and "Not affiliated with Miller Funeral and Cremation Services" in page)
    check("one card, starting this business",
          page.count('name="template"') == 1 and f'name="template" value="{PROSPECT}"' in page)
    check("asks search engines to leave it out (header and meta)",
          unindexed(r) == (True, True), unindexed(r))
    listed = client.get("/demo/b/bobs_plumbing")
    unknown = client.get("/demo/b/no_such_business")
    check("a listed business is a 404 there", listed.status_code == 404, listed.status_code)
    check("an unknown slug is a 404", unknown.status_code == 404, unknown.status_code)
    check("…and the two can't be told apart",
          listed.get_data() == unknown.get_data(), (listed.get_data(), unknown.get_data()))

    heading("starting it")
    r = start(client, PROSPECT, f"/demo/b/{PROSPECT}")
    where = r.headers.get("Location", "")
    check("starts a copy and opens its chat",
          r.status_code == 302 and f"/chat/demo-{PROSPECT}-" in where, where)
    copy = db.get_business_by_slug(where.rsplit("/", 1)[-1])
    check("the copy is a demo of Miller", copy and copy["is_demo"] == 1
          and copy["demo_of"] == db.get_business_by_slug(PROSPECT)["id"])

    heading("every page of the copy says what it is")
    for label, path in [("chat", f"/chat/{copy['slug']}"),
                        ("text", f"/chat/{copy['slug']}/text"),
                        ("portal", f"/admin/business/{copy['id']}/settings")]:
        r = client.get(path)
        page = r.get_data(as_text=True)
        check(f"{label}: the unofficial-demo line",
              r.status_code == 200 and BANNER in page and SITE in page, r.status_code)
        check(f"{label}: noindex meta tag", META in page)
        if label != "portal":
            check(f"{label}: noindex header", unindexed(r)[0])
    chat = client.get(f"/chat/{copy['slug']}").get_data(as_text=True)
    check("a cleared copy's 'start a new one' goes back to the link page",
          f'link.href = "/demo/b/{PROSPECT}"' in chat)
    r = client.get(f"/chat/{PROSPECT}")
    check("Miller's own chat page says it too, and is noindex",
          BANNER in r.get_data(as_text=True) and unindexed(r) == (True, True))

    db.get_connection().execute("UPDATE businesses SET name = 'Renamed' WHERE id = ?",
                                (copy["id"],)).connection.commit()
    check("the line names the real business even if the copy is renamed",
          demo.prospect_of(db.get_business_by_id(copy["id"]))["name"]
          == "Miller Funeral and Cremation Services")

    heading("a listed demo is unchanged")
    other = app.test_client()
    r = start(other, "bobs_plumbing", "/demo")
    bob = db.get_business_by_slug(r.headers["Location"].rsplit("/", 1)[-1])
    r = other.get(f"/chat/{bob['slug']}")
    check("no unofficial-demo line on Bob's", BANNER not in r.get_data(as_text=True))
    check("…and not noindex", unindexed(r) == (False, False), unindexed(r))
    r = other.get(f"/admin/business/{bob['id']}/settings")
    check("…nor in its portal", r.status_code == 200 and BANNER not in r.get_data(as_text=True)
          and META not in r.get_data(as_text=True))
    check("a listed demo's chat links back to the picker",
          'link.href = "/demo"' in other.get(f"/chat/{bob['slug']}").get_data(as_text=True))

    heading("only templates can be cloned")
    real = db.add_business(name="A Real Client", slug="real_client",
                           config_path="config/bobs_plumbing.yaml", twilio_number=None)
    db.add_document_section(real, "Private notes", "Owner-only text.")
    before = len(db.get_demo_businesses())
    r = start(app.test_client(), "real_client", "/demo")
    check("posting a real client's slug starts nothing",
          len(db.get_demo_businesses()) == before, len(db.get_demo_businesses()) - before)
    check("…and goes back to the picker with an error",
          r.status_code == 302 and "/demo?error=" in r.headers.get("Location", ""),
          r.headers.get("Location"))
    check("demo.clone_template refuses a business not in TEMPLATES",
          demo.clone_template("real_client") is None)
    check("…and the link page doesn't show it either",
          client.get("/demo/b/real_client").status_code == 404)

    heading("errors bring the visitor back to where they started")
    real_limit = ratelimit.demo_start
    ratelimit.demo_start = lambda ip: (False, 30)      # a limit of 0 means "none"
    try:
        fresh = app.test_client()
        r = start(fresh, PROSPECT, f"/demo/b/{PROSPECT}")
        check("rate-limited: back to the link page, with the reason",
              f"/demo/b/{PROSPECT}?error=" in r.headers.get("Location", ""),
              r.headers.get("Location"))
        r = start(app.test_client(), "bobs_plumbing", "/demo")
        check("rate-limited on a listed one: back to the picker",
              "/demo?error=" in r.headers.get("Location", ""), r.headers.get("Location"))
    finally:
        ratelimit.demo_start = real_limit
    saved = demo.MAX_LIVE
    demo.MAX_LIVE = len(db.get_demo_businesses())
    try:
        r = start(app.test_client(), PROSPECT, f"/demo/b/{PROSPECT}")
        check("the live-demo ceiling applies to prospect demos too",
              f"/demo/b/{PROSPECT}?error=" in r.headers.get("Location", ""),
              r.headers.get("Location"))
    finally:
        demo.MAX_LIVE = saved
    page = client.get(f"/demo/b/{PROSPECT}?error=Try+again+soon").get_data(as_text=True)
    check("the link page shows the error", "Try again soon" in page)

    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    for name in FAILED:
        print(f"  FAILED: {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
