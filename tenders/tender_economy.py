"""Economy presentation: unknown costs must never masquerade as zero."""
from django.template.loader import render_to_string

from .estimate_actions import economy_editable, economy_revision
from .services import economy_amounts, _parse_document_decimal


def tender_economy(user, tender, estimate, totals, notification_total, reduction, delivery, vat_rate):
    totals = totals or {}
    nmck = _parse_document_decimal(notification_total)
    base = totals.get("nmck_total")
    offer = totals.get("rrp_total")
    purchase = totals.get("purchase_total")
    complete = totals.get("state") == "current" and totals.get("complete") and totals.get("profit") is not None
    amounts = economy_amounts(offer, purchase if complete else None, delivery, vat_rate) if offer is not None else {}
    if complete and totals.get("economy_amounts") and offer == totals.get("rrp_total"):
        amounts = dict(totals["economy_amounts"])
        if not amounts["all_expenses"]:
            amounts["roi"] = None
    from .services import actual_sale_price
    actual_price = actual_sale_price(tender)
    result = {"actual": actual_price is not None and offer == actual_price, "actual_price": actual_price,
              "price_locked": getattr(tender, "outcome_status", None) == "won",
              "actual_reduction": getattr(tender, "contract_reduction_percent", None),
              "nmck": nmck, "base": base if base != nmck else None, "offer": offer,
              "offer_above_nmck": nmck is not None and offer is not None and offer > nmck,
              "purchase": purchase, "delivery": delivery, "vat_rate": vat_rate, "reduction": reduction,
              "editable": economy_editable(user, tender, estimate),
              "revision": economy_revision(estimate), "new_estimate": estimate is None,
              "complete": bool(complete), "state": totals.get("state", "unavailable"),
              "saved_economy": totals.get("saved_economy"), "saved_rrp": totals.get("saved_rrp"),
              "vat": amounts.get("vat"), "expenses": amounts.get("all_expenses"),
              "profit": amounts.get("net_profit"), "roi": amounts.get("roi"), "segments": []}
    profit = result["profit"]
    if profit is not None and profit >= 0 and offer is not None and offer > 0:
        for label, kind, value in (("Товары", "cost", purchase), ("Доставка", "delivery", delivery),
                                    ("НДС", "vat", result["vat"]), ("Прибыль", "profit", profit)):
            if value > 0:
                result["segments"].append({"label": label, "kind": kind, "percent": format(value / offer * 100, ".6f")})
    return result


def economy_results_html(economy):
    return render_to_string("tender_selection/_economy_results.html", {"tender_economy": economy})
