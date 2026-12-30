"""The portal's "Chat on your website" page: the line to paste, the websites
it may appear on, and the switch (site_chat.py)."""

from flask import abort, flash, redirect, render_template, request, url_for

import links
import site_chat
from admin import admin_bp
from admin.auth import current_user, login_required, require_business_access
from config import load_config
from db import get_business_by_id, set_config_override


@admin_bp.route("/business/<int:business_id>/website", methods=["GET", "POST"])
@login_required
def website_chat(business_id):
    require_business_access(business_id)
    business = get_business_by_id(business_id)
    if not business or business.get("is_demo"):
        abort(404)
    found = site_chat.settings(load_config(business["config_path"], business_id))
    errors, status = [], 200
    if request.method == "POST":
        found, errors = site_chat.parse(request.form)
        if not errors:
            set_config_override(business_id, site_chat.FIELD, found,
                                updated_by=current_user()["email"])
            flash("Saved. " + ("The chat is on. A website that's already open or saved by a "
                               "browser can take five minutes to catch up." if found["enabled"] else
                               "The chat is off: the button is gone within about five minutes, "
                               "and the line can stay on your website."), "success")
            return redirect(url_for("admin.website_chat", business_id=business_id))
        status = 400
    return render_template(
        "admin/website.html", business=business, found=found, errors=errors,
        hosts_text=request.form.get("hosts", "") if errors else "\n".join(found["hosts"]),
        max_hosts=site_chat.MAX_HOSTS, max_label=site_chat.MAX_LABEL,
        tag=site_chat.tag(links.public_url("site_chat_script", slug=business["slug"]))), status


@admin_bp.route("/business/<int:business_id>/website/try")
@login_required
def website_try(business_id):
    """A blank page with the client's own line on it: what visitors will see."""
    require_business_access(business_id)
    business = get_business_by_id(business_id)
    if not business or business.get("is_demo"):
        abort(404)
    return render_template("admin/website_try.html", business=business)
