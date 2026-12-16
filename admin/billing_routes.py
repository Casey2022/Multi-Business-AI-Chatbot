# admin/billing_routes.py — the Billing pages (billing.py, notes/billing.md).
#
#   /admin/billing                  operator: every business's price, first
#                                   bill date and Stripe status; sets terms
#   /admin/business/<id>/billing    owner and operator: the business's plan,
#                                   "Set up billing" (Stripe checkout) and
#                                   "Manage billing" (Stripe's portal)
#
# Demo businesses have no billing: their Billing page is a 404 and they
# aren't listed. The webhook Stripe calls is in app.py (stripe_webhook).

import logging

from flask import abort, flash, redirect, render_template, request, url_for

import billing
from admin import admin_bp
from admin.auth import (current_user, login_required, operator_required,
                        require_business_access)
from db import get_business_by_id

log = logging.getLogger("admin")


def _real_business(business_id):
    business = get_business_by_id(business_id)
    if not business or business.get("is_demo"):
        abort(404)
    return business


@admin_bp.route("/billing")
@operator_required
def billing_overview():
    from db import all_billing, get_all_businesses
    rows = all_billing()
    businesses = [{"business": b, "billing": rows.get(b["id"]) or {}}
                  for b in get_all_businesses()]
    return render_template("admin/billing_overview.html", rows=businesses,
                           mode=billing.mode(), billing=billing)


@admin_bp.route("/billing/<int:business_id>/terms", methods=["POST"])
@operator_required
def billing_terms(business_id):
    business = _real_business(business_id)
    terms, errors = billing.parse_terms(request.form)
    back = request.form.get("back") == "business"
    target = (url_for("admin.business_billing", business_id=business_id) if back
              else url_for("admin.billing_overview"))
    if errors:
        for e in errors:
            flash(f"{business['name']}: {e}", "error")
        return redirect(target)
    try:
        said = billing.save_terms(business, terms, current_user()["email"])
    except billing.BillingError as e:
        flash(f"{business['name']}: {e} Nothing was saved.", "error")
        return redirect(target)
    flash(f"{business['name']}: billing terms saved. " + " ".join(said), "success")
    return redirect(target)


@admin_bp.route("/business/<int:business_id>/billing")
@login_required
def business_billing(business_id):
    require_business_access(business_id)
    business = _real_business(business_id)
    from db import get_billing
    import admin.headers
    admin.headers.allow_forms_to(*billing.STRIPE_FORM_HOSTS)
    row = get_billing(business_id) or {}
    return render_template("admin/billing.html", business=business, row=row,
                           mode=billing.mode(), billing=billing,
                           returned=request.args.get("from") == "stripe")


@admin_bp.route("/business/<int:business_id>/billing/checkout", methods=["POST"])
@login_required
def billing_checkout(business_id):
    require_business_access(business_id)
    business = _real_business(business_id)
    import links
    user = current_user()
    # An owner's own login is the address Stripe sends receipts to; the
    # operator's isn't, so when the operator starts it, Stripe asks.
    email = None if user["is_operator"] else user["email"]
    try:
        url = billing.start_checkout(
            business,
            success_url=links.public_url("admin.business_billing",
                                         business_id=business_id, **{"from": "stripe"}),
            cancel_url=links.public_url("admin.business_billing", business_id=business_id),
            email=email)
    except billing.BillingError as e:
        flash(str(e), "error")
        return redirect(url_for("admin.business_billing", business_id=business_id))
    return redirect(url, code=303)


@admin_bp.route("/business/<int:business_id>/billing/manage", methods=["POST"])
@login_required
def billing_manage(business_id):
    require_business_access(business_id)
    business = _real_business(business_id)
    import links
    try:
        url = billing.portal_url(
            business, links.public_url("admin.business_billing", business_id=business_id))
    except billing.BillingError as e:
        flash(str(e), "error")
        return redirect(url_for("admin.business_billing", business_id=business_id))
    return redirect(url, code=303)
