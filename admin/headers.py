# admin/headers.py — what the browser is told it may do with our pages.
#
# Until 2026-10-20 no security headers were sent at all. The ones that
# matter here, each against something concrete:
#
#   Content-Security-Policy  scripts run only from our own /static files, or
#       an inline <script> carrying this response's nonce. Injected markup
#       can't run code, even if an escaping mistake lets it onto a page.
#       The first sweep found one: menu.html put a menu item's name inside
#       onsubmit="return confirm('Remove {{ name }}…')", where HTML escaping
#       doesn't help (the browser unescapes &#39; before the JavaScript
#       runs), and item names come from photo and website imports. Inline
#       handlers are gone (static/confirm-submit.js), and the policy now
#       refuses any that come back.
#   frame-ancestors 'none' / X-Frame-Options  no other site may show our
#       pages in a frame, which is how a page tricks a signed-in owner into
#       clicking Cancel or Publish on a portal they can't see. The one
#       exception is the chat on a client's website (/site/<slug>/chat),
#       which names the websites that client listed (allow_frames_from).
#   Strict-Transport-Security  once seen over HTTPS, the browser won't try
#       plain HTTP for a year. Browsers ignore it over http://127.0.0.1.
#   X-Content-Type-Options  an upload served back can't be sniffed into a
#       script. Referrer-Policy  a portal URL (business ids) isn't sent to
#       other sites in full.
#
# Hooked app-wide (after_app_request), like csrf.py, so pages outside /admin
# get the same headers.

from secrets import token_urlsafe

from flask import g

from admin import admin_bp


def nonce():
    """This response's script nonce, minted on first use."""
    if "csp_nonce" not in g:
        g.csp_nonce = token_urlsafe(16)
    return g.csp_nonce


# A template global rather than a context processor, for the reason csrf.py
# gives: imported macro files don't see the page's context.
admin_bp.add_app_template_global(nonce, "csp_nonce")


def analytics_token():
    import analytics
    return analytics.token()


admin_bp.add_app_template_global(analytics_token, "analytics_token")


def policy(script_nonce, framed_by="'none'", forms_to=()):
    # Cloudflare Web Analytics' script and the address it reports to, only
    # when it's switched on (analytics.py): otherwise nothing outside.
    import analytics
    script_from = report_to = ""
    if analytics.token():
        script_from, report_to = f" {analytics.SCRIPT_HOST}", f" {analytics.REPORT_HOST}"
    return "; ".join([
        "default-src 'self'",
        f"script-src 'self' 'nonce-{script_nonce}'{script_from}",
        # Google Fonts: the stylesheet from one host, the font files from
        # another. No inline styles anywhere (style="" was removed earlier).
        "style-src 'self' https://fonts.googleapis.com",
        "font-src https://fonts.gstatic.com",
        # blob: is photo-upload.js shrinking a photo before it's sent.
        "img-src 'self' data: blob:",
        f"connect-src 'self'{report_to}",
        "object-src 'none'",
        "base-uri 'self'",
        # forms_to: the Billing page's buttons, which end on Stripe's
        # checkout and portal (allow_forms_to). Browsers hold a redirect
        # after a form to this list too, so without it the button is dead.
        "form-action 'self'" + "".join(f" {host}" for host in forms_to),
        f"frame-ancestors {framed_by}",
    ])


HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000",
}


def allow_own_frame():
    """This response may be shown in a frame on our own pages, nowhere else:
    the chat inside the website mockup's widget (/chat/<slug>/embed, framed
    by /demo/site/<slug>). Every other page keeps frame-ancestors 'none'."""
    g.framed_by_self = True


def allow_frames_from(ancestors):
    """This response may be framed by these websites: the frame-ancestors
    value site_chat.framed_by made from a client's list. For the customer
    chat only, never a page someone signs in to."""
    g.framed_by_sites = ancestors


def allow_forms_to(*hosts):
    """This page's forms may end up on these hosts as well as our own (the
    Billing page: Stripe's checkout and customer portal, billing.py)."""
    g.forms_to = tuple(hosts)


@admin_bp.after_app_request
def add_headers(response):
    own, sites = g.get("framed_by_self", False), g.get("framed_by_sites")
    response.headers["Content-Security-Policy"] = policy(
        nonce(), sites or ("'self'" if own else "'none'"), g.get("forms_to", ()))
    if own:
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
    for name, value in HEADERS.items():
        if sites and name == "X-Frame-Options":
            continue            # it can't name a website; frame-ancestors does
        response.headers.setdefault(name, value)
    return response
