"""site_chat.py: the chat on a client's own website.

The client's site carries one line, <script src=".../site/<slug>.js">, which
draws a button and opens the chat in a frame (/site/<slug>/chat). What it
does is decided here, so turning it off or changing it never means editing
their website:

    website:
      enabled: true                # the switch on the portal's page
      hosts: [example.com]         # the websites that may show it
      label: "Chat with us"
      colour: "#1f4e5f"

The list of websites is held twice. The browser enforces it: the frame's
frame-ancestors names them and nothing else, so no other site can put a
business's chat on its own pages. And the script checks it first, so a
website that isn't listed shows nothing rather than a broken box.

A demo copy has none of this: a visitor could list any website they liked.
"""

import json
import re
from pathlib import Path

FIELD = "website"
MAX_HOSTS = 5
MAX_LABEL = 30
DEFAULT_LABEL = "Chat with us"
DEFAULT_COLOUR = "#1f4e5f"
SCRIPT = Path(__file__).resolve().parent / "static" / "site-chat.js"

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?:{_LABEL}\.)+(?:[a-z]{{2,63}}|xn--[a-z0-9-]{{2,59}})")
_COLOUR = re.compile(r"#[0-9a-f]{6}")


def host_of(text):
    """example.com from whatever an owner pastes (https://www.example.com/
    contact), or None. Letters, digits, dots and hyphens only: it goes into a
    security header, where a space or a semicolon would mean something."""
    text = (text or "").strip().lower()
    text = re.sub(r"^https?://", "", text)
    text = re.split(r"[/?#]", text, maxsplit=1)[0].rstrip(".")
    text = re.sub(r"^www\.", "", text)
    try:
        text = text.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    return text if len(text) <= 253 and _HOST.fullmatch(text) else None


def parse(form):
    """(settings, errors) from the portal's form."""
    hosts, errors = [], []
    for line in re.split(r"[\s,]+", form.get("hosts") or ""):
        if not line:
            continue
        host = host_of(line)
        if not host:
            errors.append(f"{line[:60]!r} isn't a website address")
        elif host not in hosts:
            hosts.append(host)
    if len(hosts) > MAX_HOSTS:
        errors.append(f"List at most {MAX_HOSTS} websites")
    label = " ".join((form.get("label") or "").split()) or DEFAULT_LABEL
    if len(label) > MAX_LABEL:
        errors.append(f"Keep the button's words under {MAX_LABEL} characters")
    colour = (form.get("colour") or DEFAULT_COLOUR).strip().lower()
    if not _COLOUR.fullmatch(colour):
        errors.append("The colour should look like #1f4e5f")
    on = form.get("on") == "yes"
    if on and not hosts and not errors:
        errors.append("Add the website it should appear on before turning it on")
    return {"enabled": on, "hosts": hosts, "label": label, "colour": colour}, errors


def settings(config):
    """The website settings, with anything unusable left out."""
    raw = (config or {}).get(FIELD)
    raw = raw if isinstance(raw, dict) else {}
    hosts = raw.get("hosts") if isinstance(raw.get("hosts"), list) else []
    colour = str(raw.get("colour") or "").lower()
    return {"enabled": raw.get("enabled") is True,
            "hosts": [h for h in map(host_of, map(str, hosts)) if h][:MAX_HOSTS],
            "label": str(raw.get("label") or DEFAULT_LABEL)[:MAX_LABEL],
            "colour": colour if _COLOUR.fullmatch(colour) else DEFAULT_COLOUR}


def active(business, config):
    """The settings if this business's chat is on a website now, or None."""
    if not business or business.get("is_demo") or not config:
        return None
    found = settings(config)
    return found if found["enabled"] and found["hosts"] else None


def hostnames(hosts):
    """Each website with and without www."""
    return [name for host in hosts for name in (host, f"www.{host}")]


def framed_by(hosts, local=False):
    """The frame-ancestors value: these websites over https, and our own
    pages. A server on this machine also allows pages on this machine."""
    allowed = ["'self'"] + [f"https://{name}" for name in hostnames(hosts)]
    if local:
        allowed += ["http://localhost:*", "http://127.0.0.1:*"]
    return " ".join(allowed)


def ink_on(colour):
    """Black or white, whichever reads better on the button (WCAG contrast)."""
    def channel(i):
        c = int(colour[i:i + 2], 16) / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    light = 0.2126 * channel(1) + 0.7152 * channel(3) + 0.0722 * channel(5)
    return "#ffffff" if 1.05 / (light + 0.05) >= (light + 0.05) / 0.05 else "#000000"


def script(name, found, frame_url, own_host):
    """The JavaScript /site/<slug>.js answers with."""
    hosts = hostnames(found["hosts"]) + [own_host]
    if own_host in ("localhost", "127.0.0.1"):
        hosts += ["localhost", "127.0.0.1"]
    given = {"frame": frame_url, "hosts": hosts, "name": name, "label": found["label"],
             "colour": found["colour"], "ink": ink_on(found["colour"])}
    return f"{SCRIPT.read_text(encoding='utf-8').rstrip()}({json.dumps(given)});\n"


OFF = "/* This business's website chat is switched off. */\n"


def tag(script_url):
    """The line to paste."""
    return f'<script src="{script_url}" defer></script>'
