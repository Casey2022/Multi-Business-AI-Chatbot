#!/usr/bin/env python3
"""site_shots.py — full-page pictures of a prospect's website, for the demo
that shows our chat on "their" site (notes/website_demo_builder.md, the
website mockup).

    python3 site_shots.py dragon_house           # from builds/dragon_house/pages.json
    python3 site_shots.py dragon_house --pages=3

Writes demo_sites/<slug>/: one desktop (1280 wide) and one phone (390 wide)
picture of each chosen page, as JPEG, and site.json listing them. The page
/demo/site/<slug> shows them with the chat widget on top: a picture of the
site, not a copy of it. Their links don't work and nothing of theirs runs,
so it can't pass for the real site or break when theirs changes.

Only pages site_crawl.py already read (same site, robots.txt obeyed) are
visited, by the Chrome installed on this machine through Playwright, a
local tool only (not in requirements.txt: Render never runs this).
Cookie banners, chat bubbles and other things pinned over the page are
removed before the picture is taken: they'd sit on top of our widget.
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
BUILDS = ROOT / "builds"
SITES = ROOT / "demo_sites"
MAX_PAGES = 4
MAX_HEIGHT = 9000             # px; a page longer than this is cut off at the bottom
VIEWS = {"desktop": {"width": 1280, "height": 800},
         "mobile": {"width": 390, "height": 844}}
JPEG_QUALITY = 80
AGENT_NOTE = "AnswerwickSiteReader/1.0 (a picture of a business's public pages for a demo)"

# Run in the page before the picture: anything pinned over the content
# (position fixed or sticky) goes, except a header bar across the top,
# which is part of how the site looks. A cookie notice is pinned, so it
# goes too, whatever its position.
REMOVE_OVERLAYS = r"""
() => {
  const wide = window.innerWidth * 0.6;
  let removed = 0;
  for (const el of Array.from(document.querySelectorAll("body *"))) {
    const cs = getComputedStyle(el);
    if (cs.position !== "fixed" && cs.position !== "sticky") continue;
    const r = el.getBoundingClientRect();
    const header = r.top <= 1 && r.width >= wide && r.height <= 200
                   && !/cookie|consent|gdpr/i.test(el.textContent || "");
    if (header) { el.style.position = "absolute"; continue; }
    el.remove();
    removed++;
  }
  return removed;
}
"""


# Private people: Miller's home page lists "Recent Obituaries", each a name,
# a photo and a date of death linking to an obituary (2026-11-29). The
# crawler never reads those pages (site_crawl.PRIVATE_PATHS); the pictures
# blur every link to one, and the pictures in its row, except in the site's
# own menu ("Obituaries" in the nav is just a menu item). Same list, so a
# page the crawler won't read is one the pictures won't show.
BLUR_PRIVATE = r"""
(pattern) => {
  const privatePage = new RegExp(pattern, "i");
  let blurred = 0;
  for (const a of Array.from(document.querySelectorAll("a[href]"))) {
    if (!privatePage.test(a.getAttribute("href") || "")) continue;
    if (a.closest("nav, header, [role=navigation], .menu, .nav")) continue;
    // Up from the link to the nearest element that also holds a picture:
    // the photo is often in a column of its own beside the name (Miller's
    // is three levels up, in div.wpfh_obit_list).
    let row = a;
    for (let up = 0; up < 5 && row.parentElement && !row.querySelector("img, picture"); up++) {
      row = row.parentElement;
    }
    const targets = [a, ...row.querySelectorAll("img, picture")];
    for (const el of targets) { el.style.filter = "blur(7px)"; blurred++; }
  }
  return blurred;
}
"""


class ShotProblem(Exception):
    pass


def label_for(page, crawl):
    """A short tab name: "Home" for the first page, else the page's address
    ("/dinner-menu/4398241" is "Dinner Menu"), else the link's words, else
    the title without the business's name."""
    if page["url"] == (crawl.get("pages") or [{}])[0].get("url"):
        return "Home"
    segment = next((s for s in urlsplit(page["url"]).path.split("/")
                    if re.fullmatch(r"[a-z][a-z-]{2,24}", s or "")), "")
    if segment:
        return segment.replace("-", " ").title()
    words = " ".join((page.get("link") or "").split())
    if not words or len(words) > 30:
        # "Example Diner | Catering": the part that isn't the business's name.
        name = re.split(r"\s[|–—-]\s", crawl["pages"][0].get("title") or "")[0].strip()
        parts = [p.replace(name, "").strip() for p in re.split(r"\s[|–—-]\s", page.get("title") or "")]
        words = next((p for p in parts if p), "")
    words = " ".join(words.split()) or urlsplit(page["url"]).path.strip("/").split("/")[0]
    return (words[:30] or "Page").strip().title()


def choose(crawl, limit=MAX_PAGES):
    """The pages to picture: the first page, then those with a menu picture
    on them, then the rest in the order read; web pages only (not PDFs),
    each at most once."""
    pages = [p for p in crawl.get("pages") or [] if p.get("how") == "web"]
    if not pages:
        return []
    with_menu = {pic.get("page") for pic in crawl.get("pictures") or []}
    ordered = [pages[0]] + [p for p in pages[1:] if p["url"] in with_menu] \
        + [p for p in pages[1:] if p["url"] not in with_menu]
    return ordered[:limit]


def shoot(slug, limit=MAX_PAGES, builds=None, sites=None):
    """Take the pictures; returns the manifest written to site.json."""
    from playwright.sync_api import sync_playwright
    from PIL import Image
    import io

    if not re.fullmatch(r"[a-z0-9_]{1,60}", slug or ""):
        raise ShotProblem("A slug is lowercase letters, digits and underscores.")
    path = (builds or BUILDS) / slug / "pages.json"
    if not path.exists():
        raise ShotProblem(f"No {path}: run site_crawl.py first.")
    crawl = json.loads(path.read_text())
    chosen = choose(crawl, limit)
    if not chosen:
        raise ShotProblem("pages.json has no web pages to picture.")
    folder = (sites or SITES) / slug
    folder.mkdir(parents=True, exist_ok=True)
    site = crawl.get("site", "")
    manifest = {"site": site, "start": crawl.get("start", ""),
                "taken_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "pages": []}
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        try:
            probe = browser.new_page()
            agent = f"{probe.evaluate('navigator.userAgent')} {AGENT_NOTE}"
            probe.close()
            for i, page in enumerate(chosen):
                entry = {"label": label_for(page, crawl), "url": page["url"]}
                for view, size in VIEWS.items():
                    context = browser.new_context(viewport=size, user_agent=agent,
                                                  is_mobile=view == "mobile",
                                                  device_scale_factor=1, accept_downloads=False)
                    tab = context.new_page()
                    try:
                        tab.goto(page["url"], wait_until="networkidle", timeout=45000)
                    except Exception as e:
                        context.close()
                        print(f"  skipped {page['url']} ({view}): {type(e).__name__}")
                        break
                    landed = urlsplit(tab.url).hostname or ""
                    if not landed.endswith(site):
                        context.close()
                        print(f"  skipped {page['url']}: it went to {landed}")
                        break
                    time.sleep(1.5)                  # late banners and fade-ins
                    tab.evaluate(REMOVE_OVERLAYS)
                    import site_crawl
                    tab.evaluate(BLUR_PRIVATE, site_crawl.PRIVATE_PATHS.pattern)
                    raw = tab.screenshot(full_page=True, type="png")
                    context.close()
                    image = Image.open(io.BytesIO(raw)).convert("RGB")
                    if image.height > MAX_HEIGHT:
                        image = image.crop((0, 0, image.width, MAX_HEIGHT))
                    name = f"{i + 1}-{view}.jpg"
                    image.save(folder / name, "JPEG", quality=JPEG_QUALITY, optimize=True)
                    entry[view] = {"file": name, "width": image.width, "height": image.height}
                if "desktop" in entry and "mobile" in entry:
                    manifest["pages"].append(entry)
        finally:
            browser.close()
    if not manifest["pages"]:
        raise ShotProblem("No page could be pictured.")
    (folder / "site.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description="Picture a prospect's website for its demo.")
    parser.add_argument("slug")
    parser.add_argument("--pages", type=int, default=MAX_PAGES)
    args = parser.parse_args(argv)
    started = time.monotonic()
    try:
        manifest = shoot(args.slug, max(1, min(args.pages, 8)))
    except ShotProblem as e:
        print(f"Not pictured: {e}")
        return 1
    print(f"Pictured {len(manifest['pages'])} page(s) of {manifest['site']} in "
          f"{time.monotonic() - started:.0f}s:")
    for p in manifest["pages"]:
        print(f"  {p['label']:<20} {p['url']}  ({p['desktop']['height']} px tall)")
    print(f"\nSaved demo_sites/{args.slug}/ — see /demo/site/<copy> after starting the demo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
