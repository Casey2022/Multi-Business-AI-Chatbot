#!/usr/bin/env python3
"""site_crawl.py — read a business's public website into one file, for
building a demo from it (phase 1 of notes/website_demo_builder.md).

    python3 site_crawl.py https://millerfuneralandcremationservices.com
    python3 site_crawl.py <url> --slug=miller_funeral --max-pages=20

Writes builds/<slug>/pages.json: each page's address, title and visible
text, plus every page it chose not to read and why. No model is called
here: drafting (phase 2) works from that file, so it can be re-run without
visiting the site again.

How it behaves on someone else's site, and why:

- Every request goes through web_import.fetch, so the address checks
  (public addresses only, each redirect checked again, size and time
  limits) are the same ones the owner's "read a page" uses.
- It stays on the site it was given (www. or not), and reads at most
  MAX_PAGES pages, MAX_DEPTH clicks from the first, pausing between pages.
- robots.txt is obeyed, crawl-delay included. A missing robots.txt (404)
  means no rules; one that can't be read for any other reason stops the
  crawl, since "couldn't check" isn't "allowed".
- It says what it is (USER_AGENT), and doesn't claim an owner asked.
- Links are followed best-first: a link whose words or address look like
  menu, prices, services, hours, contact, policies or FAQ is read before a
  blog post. That's the whole point of a 20-page budget.
- Hidden text and hidden links are never used (web_import's reader sets
  them aside): text a visitor can't see doesn't reach the model, and a
  hidden link isn't followed.
- Pages about private people (obituaries, tributes, guestbooks) and a
  search form's results are never followed.
- A PDF is read from its text only. A scanned PDF or a picture is listed as
  skipped, because reading it needs the model.
"""

import argparse
import functools
import hashlib
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import web_import
from web_import import WebProblem

log = logging.getLogger("site_crawl")

ROOT = Path(__file__).resolve().parent
BUILDS = ROOT / "builds"

AGENT_NAME = "AnswerwickSiteReader"
USER_AGENT = f"{AGENT_NAME}/1.0 (reads a business's public pages to build a demo of its receptionist)"
MAX_PAGES = 20
MAX_DEPTH = 3
MAX_LINKS_PER_PAGE = 300
PAUSE_SECONDS = 1.0
MAX_CRAWL_DELAY = 30          # a site asking for more than this is asking not to be crawled
TOTAL_SECONDS = 300
MAX_PAGE_CHARS = 30000

# File types that are never pages. PDFs are kept: menus and price lists.
SKIP_EXTENSIONS = re.compile(
    r"\.(jpe?g|png|gif|webp|svg|ico|bmp|tiff?|heic|mp[34]|m4a|mov|avi|webm|wav|zip|gz|rar|"
    r"css|js|json|xml|rss|ics|vcf|docx?|xlsx?|pptx?|txt|woff2?|ttf|eot)$", re.I)
# Places on a site that are for staff, shoppers' baskets or machines.
SKIP_PATHS = re.compile(
    r"/(wp-admin|wp-login|wp-json|xmlrpc|feed|cart|checkout|my-account|account|login|"
    r"signin|sign-in|logout|register|tag|author|cdn-cgi)(/|$)", re.I)
# Pages about private people, not the business: a funeral home's obituaries
# (seen on Miller's site, 2026-11-25: each one a link from the home page) or
# a guestbook. Never read, so no one's name or death reaches a demo.
PRIVATE_PATHS = re.compile(r"obituar|tribute|condolence|guestbook|guest-book|memorial-wall", re.I)
# A picture of the menu or price list, by its file name or its alt text
# ("menu-1920w.png" on Dragon House's site, 2026-11-27: the whole dinner menu
# is two pictures, and the page's text has no prices at all). Read by the
# model in site_builder.py; the crawler only fetches them.
MENU_PICTURE = re.compile(r"menu|price|special|catering|takeout|take-out", re.I)
MAX_PICTURES = 8
TRACKING_QUERY = re.compile(r"^(utm_\w+|fbclid|gclid|mc_cid|mc_eid|ref|replytocom)$", re.I)

# Words in a link's text or address, and how much a receptionist needs that
# page. Matched at the start of a word ("polic" finds policy and policies).
LINK_WORDS = {
    "menu": 6, "price": 6, "pricing": 6, "rates": 5, "fees": 5, "cost": 4,
    "service": 5, "treatment": 4, "package": 4, "option": 2,
    "hours": 6, "open": 2, "contact": 5, "location": 4, "direction": 3, "visit": 2,
    "polic": 5, "cancel": 6, "faq": 5, "question": 4, "book": 4, "appointment": 5,
    "schedul": 3, "reserv": 4, "order": 3, "cater": 3, "deliver": 3,
    "about": 3, "team": 2, "staff": 2, "who-we": 2,
    "blog": -4, "news": -3, "article": -3, "post": -2, "gallery": -2, "photo": -2,
    # "privacy" outweighs "polic": a privacy policy isn't a business policy.
    "testimonial": -1, "review": -1, "career": -4, "job": -4, "privacy": -10,
    "terms": -2, "cookie": -10, "accessibility": -3, "sitemap": -2,
}
_WORD_PATTERNS = [(re.compile(r"(?<![a-z])" + re.escape(w)), v) for w, v in LINK_WORDS.items()]


class CrawlProblem(Exception):
    """The crawl can't go ahead at all (said in words)."""


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------

def site_of(host):
    """The site a host belongs to: www.example.com and example.com are one."""
    host = (host or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def normalize(url):
    """The URL with its fragment and tracking parameters gone, the host in
    lowercase and no trailing slash: two spellings of one page look alike."""
    parts = urlsplit(url)
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    path = path.rstrip("/") or "/"
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if not TRACKING_QUERY.match(k)])
    return urlunsplit((parts.scheme.lower(), (parts.hostname or "").lower().rstrip("."),
                       path, query, ""))


def page_key(url):
    """One key per page, whatever the scheme or www.: what "seen" means."""
    parts = urlsplit(normalize(url))
    return site_of(parts.hostname) + parts.path + ("?" + parts.query if parts.query else "")


def worth_following(url, site):
    """Whether a link is a page on this site worth asking for."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or port is not None:
        return False
    if site_of(parts.hostname) != site:
        return False
    if SKIP_EXTENSIONS.search(parts.path) or SKIP_PATHS.search(parts.path) \
            or PRIVATE_PATHS.search(parts.path + "?" + parts.query):
        return False
    params = parse_qsl(parts.query, keep_blank_values=True)
    if params and sum(1 for _, v in params if not v) * 2 > len(params):
        return False                    # a search form's results (?first_name=&last_name=…)
    return True


def link_score(url, label):
    """How much a receptionist needs the page this link goes to."""
    words = (label + " " + urlsplit(url).path.replace("/", " ")).lower()
    return sum(v for pattern, v in _WORD_PATTERNS if pattern.search(words))


# ---------------------------------------------------------------------------
# A page's text and links
# ---------------------------------------------------------------------------

class _PageWithLinks(web_import._PageText):
    """web_import's reader (visible text, hidden text set aside), also
    collecting each visible link with the words on it. The words on a link
    to a private page (an obituary) aren't text: Miller's home page lists
    "Recent Obituaries", each name and date a link to one."""

    def __init__(self):
        super().__init__()
        self.links = []
        self.pictures = []                      # [(src, alt)] of visible menu pictures
        self._anchor = None                     # [href, words] while inside a visible <a>
        self._private = False                   # inside a link to a private page

    def _end_anchor(self):
        if self._anchor is not None:
            self.links.append((self._anchor[0], " ".join(" ".join(self._anchor[1]).split())))
            self._anchor = None
        self._private = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "a":
            self._end_anchor()
            self._private = bool(PRIVATE_PATHS.search(a.get("href", "")))
        if tag == "img" and self._private:
            return                              # its alt text is the person too
        super().handle_starttag(tag, attrs)
        if self._skipping() or self._hiding():
            return
        if tag == "img":
            src = (a.get("src") or a.get("data-src") or "").strip()
            name = urlsplit(src).path.rsplit("/", 1)[-1]
            if src and not src.startswith("data:") and MENU_PICTURE.search(f"{name} {a.get('alt', '')}"):
                self.pictures.append((src, " ".join(a.get("alt", "").split())))
        if tag == "a" and a.get("href", "").strip():
            self._anchor = [a["href"].strip(), []]
        elif tag == "img" and self._anchor is not None and a.get("alt"):
            self._anchor[1].append(a["alt"])

    def handle_endtag(self, tag):
        if tag.lower() == "a":
            self._end_anchor()
        super().handle_endtag(tag)

    def handle_data(self, data):
        if self._anchor is not None and not self._in_title \
                and not self._skipping() and not self._hiding():
            self._anchor[1].append(data)
        if self._private and not self._in_title:
            return
        super().handle_data(data)


def read_html(html):
    """(visible text, number of hidden runs, title, [(href, link words)],
    [(src, alt)] of visible pictures that look like a menu)."""
    parser = _PageWithLinks()
    try:
        parser.feed(html)
        parser.close()
    except Exception as e:
        log.info("HTML parsing stopped early: %s", type(e).__name__)
    parser._end_anchor()
    text, hidden, title = parser.result()
    return text, len(set(hidden)), title, parser.links, parser.pictures


def enough_text(text):
    return len(re.findall(r"[A-Za-z0-9]", text or "")) >= web_import.MIN_TEXT_CHARS


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------

def read_robots(scheme, host, resolver=None, opener=None):
    """(rules or None for "no rules", crawl delay in seconds or None).
    CrawlProblem when robots.txt exists but couldn't be read."""
    try:
        got = web_import.fetch(f"{scheme}://{host}/robots.txt", resolver=resolver, opener=opener)
    except WebProblem as e:
        status = getattr(e, "status", None)
        if status is not None and 400 <= status < 500 and status != 429:
            return None, None                  # no robots.txt: no rules
        raise CrawlProblem(f"Couldn't read {host}'s robots.txt, so the site wasn't read: {e}")
    rules = RobotFileParser()
    rules.parse(web_import.decode(got["body"], got["charset"]).splitlines())
    return rules, rules.crawl_delay(AGENT_NAME)


def allowed(rules, url):
    return rules is None or rules.can_fetch(AGENT_NAME, url)


# ---------------------------------------------------------------------------
# The crawl
# ---------------------------------------------------------------------------

def _read_body(got):
    """(text, how, hidden run count, title, links, note, pictures) for a
    fetched page, or a str: the reason it wasn't read."""
    import photo_import
    body, media = got["body"], got["type"]
    if photo_import.sniff_pdf(body) or media == "application/pdf":
        contents = photo_import.pdf_contents(body)
        if contents is None:
            return "a PDF, and the PDF reader isn't installed"
        if not enough_text(contents["text"]):
            return "a PDF whose pages are pictures (reading it needs the model)"
        note = (f"{len(contents['scan_pages'])} page(s) are pictures and weren't read"
                if contents["scan_pages"] else "")
        return contents["text"], "pdf_text", len(contents["hidden"]), "", [], note, []
    if photo_import.sniff_image(body) or media.startswith("image/"):
        return "a picture (reading it needs the model)"
    if media and not ("html" in media or media.startswith("text/") or "xml" in media):
        return f"not a web page ({media})"
    text, hidden, title, links, pictures = read_html(web_import.decode(body, got["charset"]))
    if not enough_text(text):
        return ("almost no text: probably built by a script the reader can't run "
                "(a screenshot or PDF of it can be read instead)")
    return text, "web", hidden, title, links, "", pictures


def crawl(start_url, max_pages=MAX_PAGES, resolver=None, opener=None,
          sleep=time.sleep, clock=time.monotonic):
    """{"start", "site", "read_at", "agent", "robots", "pages", "skipped",
    "pictures"}. pages: [{"url", "title", "how", "depth", "link", "text",
    "hidden_runs", "note"}] in the order read; skipped: [{"url", "why"}];
    pictures: [{"url", "page", "alt", "type", "sha256", "data"}], menu
    pictures shown on the pages read (save() writes data to a file)."""
    try:
        scheme, host, _port, path = web_import.check_url(start_url)
    except WebProblem as e:
        raise CrawlProblem(str(e))
    start = normalize(f"{scheme}://{host}{path}")
    site = site_of(host)
    base_opener = opener or functools.partial(web_import._open, user_agent=USER_AGENT)

    def opener(scheme, address, host, port, path, deadline):
        # fetch follows redirects itself; this stops one that leaves the
        # site before anything is asked of the other site.
        if site_of(host) != site:
            raise WebProblem(f"redirected off the site, to {host}")
        return base_opener(scheme, address, host, port, path, deadline)

    def picture_opener(scheme, address, host, port, path, deadline):
        # A picture the site's own page shows may be on its image host (a
        # site builder's CDN): fetching it is what any visitor's browser
        # does. fetch's address checks still apply to every hop.
        return base_opener(scheme, address, host, port, path, deadline)

    rules, delay = read_robots(scheme, host, resolver, opener)
    if delay is not None and delay > MAX_CRAWL_DELAY:
        raise CrawlProblem(f"{host}'s robots.txt asks for {delay:g} seconds between pages, "
                           "so the site wasn't read.")
    pause = max(PAUSE_SECONDS, float(delay or 0))

    deadline = clock() + TOTAL_SECONDS
    pages, skipped = [], []
    queued = {page_key(start)}
    queue = [{"url": start, "depth": 0, "score": float("inf"), "order": 0, "link": ""}]
    texts = {}                                  # text hash -> url, to drop the same page twice
    read = set()                                # page keys fetched, after redirects
    order, asked = 0, 0
    wanted = []                                 # menu pictures seen: [{"url", "page", "alt"}]

    while queue and len(pages) < max_pages:
        if clock() > deadline:
            skipped.append({"url": queue[0]["url"],
                            "why": f"stopped: the crawl took over {TOTAL_SECONDS // 60} minutes"})
            break
        best = max(queue, key=lambda c: (c["score"], -c["order"]))
        queue.remove(best)
        url = best["url"]
        if not allowed(rules, url):
            skipped.append({"url": url, "why": "robots.txt asks readers not to"})
            continue
        if asked:
            sleep(pause)
        asked += 1
        try:
            got = web_import.fetch(url, resolver=resolver, opener=opener)
        except WebProblem as e:
            skipped.append({"url": url, "why": str(e)})
            continue
        final = normalize(got["url"])
        if site_of(urlsplit(final).hostname) != site:
            skipped.append({"url": url, "why": f"redirected off the site, to {final}"})
            continue
        if final != url and not allowed(rules, final):
            skipped.append({"url": url, "why": "redirected to a page robots.txt asks readers not to"})
            continue
        if page_key(final) in read:
            skipped.append({"url": url, "why": f"redirects to {final}, already read"})
            continue
        read.add(page_key(final))
        queued.add(page_key(final))

        body = _read_body(got)
        if isinstance(body, str):
            skipped.append({"url": final, "why": body})
            continue
        text, how, hidden, title, links, note, pictures = body
        for src, alt in pictures:
            target = urljoin(final, src)
            if target not in [w["url"] for w in wanted]:
                wanted.append({"url": target, "page": final, "alt": alt})
        digest = hashlib.sha256(" ".join(text.split()).encode()).hexdigest()
        if digest in texts:
            skipped.append({"url": final, "why": f"the same text as {texts[digest]}"})
            continue
        texts[digest] = final
        pages.append({"url": final, "title": title, "how": how, "depth": best["depth"],
                      "link": best["link"], "text": text[:MAX_PAGE_CHARS],
                      "hidden_runs": hidden, "note": note})

        if best["depth"] >= MAX_DEPTH:
            continue
        for href, label in links[:MAX_LINKS_PER_PAGE]:
            if href.startswith(("mailto:", "tel:", "javascript:", "#", "sms:")):
                continue
            target = normalize(urljoin(final, href))
            key = page_key(target)
            if key in queued or not worth_following(target, site):
                continue
            queued.add(key)
            order += 1
            queue.append({"url": target, "depth": best["depth"] + 1, "order": order,
                          "score": link_score(target, label) - best["depth"], "link": label})

    got_pictures = []
    seen = set()
    for w in wanted:
        if len(got_pictures) >= MAX_PICTURES:
            skipped.append({"url": w["url"], "why": f"more than {MAX_PICTURES} menu pictures"})
            continue
        if clock() > deadline:
            skipped.append({"url": w["url"], "why": f"stopped: the crawl took over "
                                                    f"{TOTAL_SECONDS // 60} minutes"})
            break
        try:
            on_site = site_of(urlsplit(w["url"]).hostname or "") == site
        except ValueError:
            on_site = False
        if on_site and not allowed(rules, w["url"]):
            skipped.append({"url": w["url"], "why": "robots.txt asks readers not to"})
            continue
        if asked:
            sleep(pause)
        asked += 1
        try:
            got = web_import.fetch(w["url"], resolver=resolver, opener=picture_opener)
        except WebProblem as e:
            skipped.append({"url": w["url"], "why": str(e)})
            continue
        import photo_import
        kind = photo_import.sniff_image(got["body"])
        if not kind:
            skipped.append({"url": w["url"], "why": "not a picture the model can read"})
            continue
        digest = hashlib.sha256(got["body"]).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        got_pictures.append({**w, "type": kind, "sha256": digest, "data": got["body"]})

    return {"start": start, "site": site,
            "read_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "agent": USER_AGENT, "robots": "rules" if rules is not None else "none",
            "pages": pages, "skipped": skipped, "pictures": got_pictures}


# ---------------------------------------------------------------------------
# Saving, and the command line
# ---------------------------------------------------------------------------

def default_slug(url):
    host = urlsplit(url if "://" in url else "https://" + url).hostname or ""
    return re.sub(r"[^a-z0-9]+", "_", site_of(host).split(".")[0]).strip("_") or "site"


def save(result, slug, builds=None):
    """Write builds/<slug>/pages.json, and each menu picture to
    builds/<slug>/pictures/<sha256>.<ext>; returns pages.json's path."""
    if not re.fullmatch(r"[a-z0-9_]{1,60}", slug or ""):
        raise CrawlProblem("A slug is lowercase letters, digits and underscores.")
    folder = (builds or BUILDS) / slug
    folder.mkdir(parents=True, exist_ok=True)
    listed = []
    for pic in result.get("pictures") or []:
        name = f"{pic['sha256']}.{pic['type'].split('/')[-1]}"
        if "data" in pic:
            (folder / "pictures").mkdir(exist_ok=True)
            (folder / "pictures" / name).write_bytes(pic["data"])
        listed.append({k: v for k, v in pic.items() if k != "data"} | {"file": f"pictures/{name}"})
    path = folder / "pages.json"
    path.write_text(json.dumps({**result, "pictures": listed}, indent=2, ensure_ascii=False) + "\n")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read a business's public website for a demo.")
    parser.add_argument("url")
    parser.add_argument("--slug", help="folder name under builds/ (default: from the site's name)")
    parser.add_argument("--max-pages", type=int, default=MAX_PAGES)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    slug = args.slug or default_slug(args.url)
    started = time.monotonic()
    try:
        result = crawl(args.url, max_pages=max(1, args.max_pages))
        path = save(result, slug)
    except CrawlProblem as e:
        print(f"Not read: {e}")
        return 1
    print(f"Read {len(result['pages'])} page(s) of {result['site']} in "
          f"{time.monotonic() - started:.0f}s (robots.txt: {result['robots']}).\n")
    for p in result["pages"]:
        extra = f"  [{p['note']}]" if p["note"] else ""
        print(f"  {len(p['text']):>6} chars  {p['how']:<8} {p['url']}{extra}")
    for p in result.get("pictures") or []:
        print(f"  {len(p['data']):>6} bytes  picture  {p['url']}  (on {p['page']})")
    if result["skipped"]:
        print("\nSkipped:")
        for s in result["skipped"]:
            print(f"  {s['url']}\n      {s['why']}")
    print(f"\nSaved {path.relative_to(ROOT)}")
    return 0 if result["pages"] else 1


if __name__ == "__main__":
    sys.exit(main())
