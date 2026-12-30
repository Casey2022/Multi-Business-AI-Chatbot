#!/usr/bin/env python3
"""demo_site_test.py: our chat on a prospect's own website (the mockup).

Run it:  python3 demo_site_test.py

/demo/site/<slug> shows full-page pictures of a prospect's pages
(site_shots.py) with the chat widget over them. What has to hold:
  - it exists only for an unlisted template (or a visitor's copy of one)
    whose pictures are on disk; a listed business, an unknown slug or a
    prospect with no pictures is a 404;
  - it says what it is (unofficial, not affiliated, links don't work),
    asks search engines to leave it out, and so do its pictures;
  - only pictures site.json lists are served (no path from the URL);
  - the chat inside the widget (/chat/<slug>/embed) may be framed by our
    own pages only, and every other page still by none;
  - "Try it" lands a prospect with pictures on the mockup, and one
    without (Miller) on the chat page as before.
Also site_shots.py's choices (which pages, what their tabs say), offline.
"""

import json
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
db.DB_PATH = Path(tempfile.mkdtemp(prefix="demo_site_test_")) / "test.db"
import vector_boot
vector_boot.run_in_subprocess = lambda *a, **k: None

PASSED, FAILED = [], []
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          + (f"\n         {detail}" if detail and not condition else ""))


def heading(text):
    print(f"\n{text}\n{'-' * len(text)}")


def token(client, path):
    page = client.get(path).get_data(as_text=True)
    return re.search(r'name="_csrf_token" value="([^"]+)"', page).group(1)


def pictures(folder, slug, labels=("Home", "Dinner Menu")):
    site = folder / slug
    site.mkdir(parents=True, exist_ok=True)
    pages = []
    for i, label in enumerate(labels, 1):
        entry = {"label": label, "url": f"https://example.com/{i}"}
        for view, width in (("desktop", 1280), ("mobile", 390)):
            (site / f"{i}-{view}.jpg").write_bytes(JPEG)
            entry[view] = {"file": f"{i}-{view}.jpg", "width": width, "height": 2000}
        pages.append(entry)
    (site / "site.json").write_text(json.dumps({"site": "example.com", "pages": pages}))


def main():
    import app as app_module
    import demo
    import ratelimit
    import site_shots
    ratelimit.DEMO_PER_MINUTE = ratelimit.DEMO_PER_HOUR = 1000
    app = app_module.app
    db.init_db()
    sites = Path(tempfile.mkdtemp(prefix="demo_sites_"))
    demo.SITES_DIR = str(sites)
    pictures(sites, "dragon_house")
    pictures(sites, "bobs_plumbing")              # a listed business: never a mockup
    (sites / "secret.txt").write_text("not a picture")
    client = app.test_client()

    heading("which businesses have a website mockup")
    check("an unlisted template with pictures has its pages",
          [p["label"] for p in demo.site_pictures("dragon_house") or []] == ["Home", "Dinner Menu"])
    check("a listed business never does, even with pictures on disk",
          demo.site_pictures("bobs_plumbing") is None)
    check("a prospect with no pictures doesn't", demo.site_pictures("miller_funeral") is None)
    (sites / "dragon_house" / "2-mobile.jpg").rename(sites / "dragon_house" / "2-mobile.bak")
    check("a page whose picture is missing is left out",
          [p["label"] for p in demo.site_pictures("dragon_house")] == ["Home"])
    (sites / "dragon_house" / "2-mobile.bak").rename(sites / "dragon_house" / "2-mobile.jpg")
    manifest = sites / "dragon_house" / "site.json"
    good = manifest.read_text()
    bad = json.loads(good)
    bad["pages"][0]["desktop"]["file"] = "../secret.txt"
    manifest.write_text(json.dumps(bad))
    check("a file name in site.json that isn't one of ours is refused",
          [p["label"] for p in demo.site_pictures("dragon_house")] == ["Dinner Menu"])
    manifest.write_text(good)

    heading("Try it")
    r = client.post("/demo/start", data={"_csrf_token": token(client, "/demo/b/dragon_house"),
                                         "template": "dragon_house"})
    where = r.headers.get("Location", "")
    check("a prospect with pictures lands on the mockup of its own website",
          "/demo/site/demo-dragon_house-" in where, where)
    copy = where.rsplit("/", 1)[-1]
    other = app.test_client()
    r = other.post("/demo/start", data={"_csrf_token": token(other, "/demo/b/miller_funeral"),
                                        "template": "miller_funeral"})
    check("one without (Miller) lands on the chat page, as before",
          "/chat/demo-miller_funeral-" in r.headers.get("Location", ""), r.headers.get("Location"))
    miller = r.headers["Location"].rsplit("/", 1)[-1]
    r = other.post("/demo/start", data={"_csrf_token": token(other, "/demo"),
                                        "template": "bobs_plumbing"})
    bob = r.headers["Location"].rsplit("/", 1)[-1]
    check("a listed business lands on the chat page", "/chat/demo-bobs_plumbing-" in
          r.headers["Location"])

    heading("Chat as a customer, in the portal")
    def customer_link(who, slug):
        row = db.get_business_by_slug(slug)
        page = who.get(f"/admin/business/{row['id']}/settings").get_data(as_text=True)
        found = re.search(r'href="([^"]+)"[^>]*>Chat as a customer</a>', page)
        return found.group(1) if found else None
    row = db.get_business_by_slug(copy)
    for tab in ("settings", "appointments", "knowledge", "menu"):
        r = client.get(f"/admin/business/{row['id']}/{tab}")
        check(f"{tab} opens for a business that takes no bookings", r.status_code == 200, r.status_code)
    check("a copy with a website mockup goes back to it, the same copy",
          customer_link(client, copy) == f"/demo/site/{copy}", customer_link(client, copy))
    check("any other business goes to the chat page",
          customer_link(other, bob) == f"/chat/{bob}", customer_link(other, bob))

    heading("the mockup page")
    r = client.get(f"/demo/site/{copy}")
    page = r.get_data(as_text=True)
    check("it opens for the visitor's copy", r.status_code == 200, r.status_code)
    check("it says what it is: a picture, unofficial, not affiliated, links don't work",
          "unofficial demo" in page and "not affiliated with Dragon House Chinese Restaurant" in page
          and "links don&rsquo;t work" in page)
    check("noindex, header and meta",
          "noindex" in r.headers.get("X-Robots-Tag", "")
          and '<meta name="robots" content="noindex, nofollow">' in page)
    check("a tab for each pictured page",
          len(re.findall(r'class="sitemock-tab[ "]', page)) == 2)
    check("the picture: desktop, and a phone one for narrow screens",
          f"/demo/site/{copy}/picture/0-desktop.jpg" in page
          and f"/demo/site/{copy}/picture/0-mobile.jpg" in page)
    check("the widget opens the embedded chat; without script, a link to the chat page",
          f'data-src="/chat/{copy}/embed"' in page and f'href="/chat/{copy}"' in page
          and "widget.js" in page)
    check("?page= picks the tab",
          f"/picture/1-desktop.jpg" in client.get(f"/demo/site/{copy}?page=1").get_data(as_text=True))
    check("…and one out of range shows the first",
          "/picture/0-desktop.jpg" in client.get(f"/demo/site/{copy}?page=9").get_data(as_text=True))
    check("the template's own mockup works too",
          client.get("/demo/site/dragon_house").status_code == 200)
    for label, slug in [("a listed business's copy", bob), ("a listed business", "bobs_plumbing"),
                        ("a prospect with no pictures (Miller's copy)", miller),
                        ("an unknown slug", "no_such_business")]:
        check(f"{label}: 404", client.get(f"/demo/site/{slug}").status_code == 404)

    heading("the pictures")
    r = client.get(f"/demo/site/{copy}/picture/1-mobile.jpg")
    check("a listed picture is served as a JPEG, noindex",
          r.status_code == 200 and r.get_data() == JPEG and r.mimetype == "image/jpeg"
          and "noindex" in r.headers.get("X-Robots-Tag", ""))
    for path in ("5-desktop.jpg", "0-tablet.jpg", "0-..%2Fsecret.txt"):
        check(f"/picture/{path}: 404", client.get(f"/demo/site/{copy}/picture/{path}").status_code == 404)
    check("a listed business's pictures: 404",
          client.get(f"/demo/site/{bob}/picture/0-desktop.jpg").status_code == 404)

    heading("framing")
    r = client.get(f"/chat/{copy}/embed")
    page = r.get_data(as_text=True)
    csp = r.headers.get("Content-Security-Policy", "")
    check("the embedded chat may be framed by our own pages only",
          "frame-ancestors 'self'" in csp and r.headers.get("X-Frame-Options") == "SAMEORIGIN", csp)
    check("…and is the chat without its bar, notes or tour",
          'id="chatForm"' in page and 'class="topnav"' not in page and "demo-tour.js" not in page
          and "chatembed" in page)
    check("…and a cleared chat's link leaves the frame", 'link.target = "_top"' in page)
    for path in (f"/chat/{copy}", f"/demo/site/{copy}", "/demo", "/admin/login"):
        r = client.get(path)
        check(f"{path}: still framed by no one",
              "frame-ancestors 'none'" in r.headers.get("Content-Security-Policy", "")
              and r.headers.get("X-Frame-Options") == "DENY")

    heading("site_shots.py: which pages, and their tabs")
    crawl = {"site": "example.com", "pages": [
        {"url": "https://example.com/", "title": "Example Diner | Penfield", "how": "web"},
        {"url": "https://example.com/about-us/", "title": "About", "how": "web", "link": "About us"},
        {"url": "https://example.com/prices.pdf", "title": "", "how": "pdf_text"},
        {"url": "https://example.com/dinner-menu/4398241", "title": "Example Diner Dinner Menu",
         "how": "web", "link": "Take a look at our delicious dinner menu"},
        {"url": "https://example.com/p/12", "title": "Example Diner | Catering", "how": "web",
         "link": "Take a look at our catering options for parties"}],
        "pictures": [{"page": "https://example.com/dinner-menu/4398241"}]}
    chosen = [p["url"] for p in site_shots.choose(crawl)]
    check("the first page, then pages with a menu picture, then the rest; web pages only",
          chosen == ["https://example.com/", "https://example.com/dinner-menu/4398241",
                     "https://example.com/about-us/", "https://example.com/p/12"], chosen)
    check("at most the limit", len(site_shots.choose(crawl, 2)) == 2)
    labels = [site_shots.label_for(p, crawl) for p in crawl["pages"] if p["how"] == "web"]
    check("tabs: Home, then the page's address, else short link words, else the title",
          labels == ["Home", "About Us", "Dinner Menu", "Catering"], labels)

    source = (ROOT / "site_shots.py").read_text()
    check("pictures blur links to the pages the crawler won't read (obituaries), "
          "by the crawler's own list",
          "tab.evaluate(BLUR_PRIVATE, site_crawl.PRIVATE_PATHS.pattern)" in source
          and 'el.style.filter = "blur(' in source and 'querySelectorAll("img, picture")' in source)

    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    for name in FAILED:
        print(f"  FAILED: {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
