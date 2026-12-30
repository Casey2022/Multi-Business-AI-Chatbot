#!/usr/bin/env python3
"""site_chat_test.py: the chat on a client's own website.

Run it:  python3 site_chat_test.py

Held here:
- only the websites a business lists may frame its chat, and no other page
  of ours can be framed by them;
- what's typed as a website can't add anything to the security header, and
  a business's name can't add anything to the script;
- off, a demo and an unknown slug: a script that does nothing, no chat;
- the portal page saves, refuses and switches off, for its own owner only;
- the chat in the frame says it's an AI and how to reach a person.
No network. What the button does in a browser was checked by hand.
"""

import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update(SECRET_KEY="b" * 64, COOKIE_SECURE="false",
                  ANTHROPIC_API_KEY="fake", VOYAGE_API_KEY="fake")
for name in ("ADMIN_EMAIL", "SMTP_HOST", "DATA_DIR"):
    os.environ.pop(name, None)

import db
db.DB_PATH = Path(tempfile.mkdtemp(prefix="site_chat_test_")) / "test.db"
import vector_boot
vector_boot.run_in_subprocess = lambda *a, **k: None
logging.disable(logging.CRITICAL)

import app as app_module
import config_check
import demo
import site_chat
from config import load_config

app = app_module.app
MILLER = db.get_business_by_slug("miller_funeral")
BOB = db.get_business_by_slug("bobs_plumbing")
SLUG, SITE = MILLER["slug"], "millerfuneralandcremationservices.com"
LIVE = "https://answerwick.test"
PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}"
          + (f"\n         {detail}" if detail and not condition else ""))


def heading(text):
    print(f"\n{text}\n" + "-" * len(text))


def put(business, **fields):
    db.set_config_override(business["id"], "website", {
        "enabled": True, "hosts": [SITE], "label": "Chat with us", "colour": "#1f4e5f",
        **fields}, updated_by="test")


def get(path, base=LIVE):
    return app.test_client().get(path, base_url=base)


def ancestors(response):
    policy = response.headers.get("Content-Security-Policy", "")
    return policy.split("frame-ancestors ")[1].split(";")[0]


def given(text):
    """The settings the script was handed."""
    return json.loads(re.search(r"\}\)\((\{.*\})\);\s*$", text, re.S).group(1))


def test_words():
    heading("what an owner types")
    for typed, want in [("example.com", "example.com"), ("https://www.Example.com/contact?x=1", "example.com"),
                        ("shop.example.co.uk", "shop.example.co.uk"), ("bücher.example", "xn--bcher-kva.example"),
                        ("example.com.", "example.com"),
                        ("example.com; script-src *", None), ("*.example.com", None), ("*", None),
                        ("https://", None), ("localhost", None), ("10.0.0.1", None),
                        ("example.com:8080", None), ("'self'", None), ("exa mple.com", None), ("", None)]:
        got = site_chat.host_of(typed)
        check(f"{typed!r} -> {want!r}", got == want, got)
    found, errors = site_chat.parse({"on": "yes", "hosts": ""})
    check("on with no website: refused", errors, found)
    found, errors = site_chat.parse({"on": "yes", "hosts": "a.com www.a.com\nb.com"})
    check("www and a repeat count once", found["hosts"] == ["a.com", "b.com"] and not errors, found)
    check("six websites: refused", site_chat.parse(
        {"hosts": " ".join(f"a{i}.com" for i in range(6))})[1])
    check("a colour that isn't one: refused", site_chat.parse({"colour": "red;}"})[1])
    for colour, ink in [("#1f4e5f", "#ffffff"), ("#ffffff", "#000000"), ("#ffe100", "#000000"),
                        ("#000000", "#ffffff")]:
        check(f"words on {colour} are {ink}", site_chat.ink_on(colour) == ink)
    kept = site_chat.settings({"website": {"enabled": "yes", "hosts": ["x y", "ok.com"], "colour": 5}})
    check("a hand-edited config: the unusable parts are left out", kept == {
        "enabled": False, "hosts": ["ok.com"], "label": "Chat with us",
        "colour": site_chat.DEFAULT_COLOUR}, kept)


def test_off():
    heading("off means nothing at all")
    copy = demo.clone_template(SLUG)["business"]
    put(copy)
    for what, slug in (("Miller before it's switched on", SLUG), ("a demo that listed a website", copy["slug"]),
                       ("a slug nobody has", "nobody")):
        r = get(f"/site/{slug}.js")
        check(f"{what}: a script that does nothing", r.status_code == 200
              and r.get_data(as_text=True) == site_chat.OFF
              and r.mimetype == "text/javascript", r.get_data(as_text=True)[:80])
        check("…and no chat to frame", get(f"/site/{slug}/chat").status_code == 404)
    put(MILLER)
    second = demo.clone_template(SLUG)["business"]
    check("a demo copy doesn't get the business's website settings",
          "website" not in db.get_config_overrides(second["id"]))


def test_on():
    heading("on, for the websites listed")
    r = get(f"/site/{SLUG}.js")
    settings = given(r.get_data(as_text=True))
    check("the script opens our chat, over https", settings["frame"] == f"{LIVE}/site/{SLUG}/chat", settings)
    check("…on the website with and without www, and our own try page",
          settings["hosts"] == [SITE, f"www.{SITE}", "answerwick.test"], settings["hosts"])
    check("…and is kept five minutes, so the switch works", "max-age=300" in r.headers["Cache-Control"])
    r = get(f"/site/{SLUG}/chat")
    check("the chat may be framed by exactly those", ancestors(r)
          == f"'self' https://{SITE} https://www.{SITE}", ancestors(r))
    check("…with no older header saying otherwise", "X-Frame-Options" not in r.headers)
    page = r.get_data(as_text=True)
    check("it says it's an AI, and the number for a person",
          "AI assistant" in page and "(585) 424-3700" in page)
    check("it can start a new chat, and has no link to our demos",
          page.count('id="newChat"') == 1 and "/demo" not in page)
    check("it's light, whatever our own site's switch says",
          'data-theme="light"' in page and "simon-theme" not in page)
    check("nothing counts the client's visitors", "cloudflareinsights" not in page)
    for path in (f"/chat/{SLUG}", "/admin/login", "/demo"):
        check(f"{path}: still framed by nobody", ancestors(get(path)) == "'none'"
              and get(path).headers.get("X-Frame-Options") == "DENY")
    check("this machine's pages are allowed only by a server on this machine",
          "localhost" not in ancestors(r) and "http://localhost:*" in ancestors(
              get(f"/site/{SLUG}/chat", base="http://localhost:5001")))

    nasty = '</script><script>alert("x")\u2028'
    text = site_chat.script(nasty, site_chat.settings(
        {"website": {"enabled": True, "hosts": [SITE]}}), "https://a.test/f", "a.test")
    check("a name can't break out of the script", given(text)["name"] == nasty and "\u2028" not in text)


def login(email):
    client = app.test_client()
    page = client.get("/admin/login").get_data(as_text=True)
    token = re.search(r'name="_csrf_token" value="([^"]+)"', page).group(1)
    client.post("/admin/login", data={"_csrf_token": token, "email": email,
                                      "password": "pw-for-tests-123"})
    with client.session_transaction() as s:
        return client, s.get("csrf_token")


def test_portal():
    heading("the portal page")
    db.create_user("owner@miller.test", "pw-for-tests-123", business_id=MILLER["id"])
    db.create_user("owner@bob.test", "pw-for-tests-123", business_id=BOB["id"])
    db.clear_config_override(MILLER["id"], "website")
    client, csrf = login("owner@miller.test")
    url = f"/admin/business/{MILLER['id']}/website"
    page = client.get(url).get_data(as_text=True)
    check("it starts off, with Miller's website filled in and the line to paste",
          SITE in page and f"/site/{SLUG}.js" in page and "&lt;script" in page
          or "&#34;" in page and SITE in page, page[:200])

    def save(**fields):
        return client.post(url, data={"_csrf_token": csrf, "hosts": SITE, "on": "yes",
                                      "label": "Ask us", "colour": "#336699", **fields})

    def now():
        return site_chat.settings(load_config(MILLER["config_path"], MILLER["id"]))

    check("saved, it's on", save().status_code == 302 and now() == {
        "enabled": True, "hosts": [SITE], "label": "Ask us", "colour": "#336699"}, now())
    check("…and Settings says where", f"On, for {SITE}" in client.get(
        f"/admin/business/{MILLER['id']}/settings").get_data(as_text=True))
    r = save(hosts="not a website!")
    check("a bad address: said, nothing saved, what they typed kept",
          r.status_code == 400 and "not a website!" in r.get_data(as_text=True)
          and now()["hosts"] == [SITE])
    save(on="no")
    check("switched off: the script does nothing",
          get(f"/site/{SLUG}.js").get_data(as_text=True) == site_chat.OFF)
    check("without our form's token: refused",
          client.post(url, data={"hosts": SITE, "on": "yes"}).status_code in (400, 403)
          and not now()["enabled"])
    other, other_csrf = login("owner@bob.test")
    check("another business's owner: refused", other.get(url).status_code in (403, 404)
          and other.post(url, data={"_csrf_token": other_csrf, "hosts": SITE, "on": "yes"}).status_code
          in (403, 404) and not now()["enabled"])
    copy = demo.clone_template(SLUG)
    db.create_user("op@site.test", "pw-for-tests-123", is_operator=True)
    op, _ = login("op@site.test")
    check("a demo has no such page", op.get(
        f"/admin/business/{copy['business']['id']}/website").status_code == 404)
    check("the try page loads the same line", f"/site/{SLUG}.js" in client.get(
        url + "/try").get_data(as_text=True))


def test_config():
    heading("the YAML is checked")

    def said(website):
        found = []
        config_check._check_website(website, lambda *a: found.append(a))
        return found
    check("a good one: nothing to say", said({"enabled": False, "hosts": [SITE]}) == []
          and said(None) == [])
    check("a bad address, a bare name and a bad switch are each said",
          said({"hosts": ["a b"]}) and said({"hosts": SITE}) and said({"enabled": "maybe"}))


def main():
    test_words()
    test_off()
    test_on()
    test_portal()
    test_config()
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    for name in FAILED:
        print(f"  FAILED: {name}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
