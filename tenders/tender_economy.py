"""Economy presentation: unknown costs must never masquerade as zero."""
from .estimate_actions import economy_editable, economy_revision
from .services import actual_sale_price, economy_amounts, _parse_document_decimal


def tender_economy(user, tender, estimate, totals, notification_total, reduction, delivery, vat_rate):
    totals = totals or {}
    actual = actual_sale_price(tender)
    nmck = _parse_document_decimal(notification_total)
    base = totals.get("nmck_total")
    offer = actual if actual is not None else totals.get("rrp_total")
    purchase = totals.get("purchase_total")
    complete = totals.get("state") == "current" and totals.get("complete") and totals.get("profit") is not None
    amounts = economy_amounts(offer, purchase if complete else None, delivery, vat_rate) if offer is not None else {}
    if complete and totals.get("economy_amounts") and offer == totals.get("rrp_total"):
        amounts = dict(totals["economy_amounts"])
        if not amounts["all_expenses"]:
            amounts["roi"] = None
    result = {"nmck": nmck, "base": base if base != nmck else None, "offer": offer,
              "offer_above_nmck": actual is None and nmck is not None and offer is not None and offer > nmck,
              "purchase": purchase, "delivery": delivery, "vat_rate": vat_rate, "reduction": reduction,
              "actual": actual is not None, "editable": economy_editable(user, tender, estimate),
              "revision": economy_revision(estimate), "new_estimate": estimate is None,
              "complete": bool(complete), "state": totals.get("state", "unavailable"),
              "vat": amounts.get("vat"), "expenses": amounts.get("all_expenses"),
              "profit": amounts.get("net_profit"), "roi": amounts.get("roi"), "segments": []}
    profit = result["profit"]
    if profit is not None and profit >= 0 and offer is not None and offer > 0:
        for label, kind, value in (("Товары", "cost", purchase), ("Доставка", "delivery", delivery),
                                    ("НДС", "vat", result["vat"]), ("Прибыль", "profit", profit)):
            if value > 0:
                result["segments"].append({"label": label, "kind": kind, "percent": format(value / offer * 100, ".6f")})
    return result
