"""Participation strategy uses the same current economy as the product workspace."""
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

from tenders.services import economy_amounts, _price_for_roi

D = Decimal
HUNDRED = D("100")
CENT = D("0.01")


def _decimal(value):
    try:
        number = D(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _pct(value, rounding=ROUND_HALF_UP):
    return value.quantize(CENT, rounding=rounding)


def strategy_for(economy, stats, settings, *, risk=None, risk_pending=False, input_status=None):
    """Read-only, no data refresh or forecast adjustment."""
    economy = economy or {}
    charts = (stats or {}).get("charts") or {}
    risk_level = (risk or {}).get("risk_level", "unknown")
    if (risk_pending and risk_level not in {"medium", "high"}) or (risk or {}).get("stale"):
        risk_level = "unknown"
    result = {"complete": False, "risk_level": risk_level, "market": stats,
              "risk_pending": risk_pending,
              "reason": "Заполните себестоимость всех товаров во вкладке «Товары»."}
    if not economy.get("complete"):
        status = input_status or {}
        if status.get("financial_state", status.get("state")) in {"stale", "unknown"}:
            result["reason"] = "Сохранённый расчёт требует проверки актуальности."
            result["conditions_reason"] = status.get("conditions_reason")
            result["input_issues"] = [line for line in status.get("lines", []) if line.get("reason")]
        elif economy.get("purchase") is not None:
            result["reason"] = "Проверьте, что все этапы товаров имеют подтверждённую цену."
        return result
    nmck = _decimal(economy.get("nmck"))
    base = _decimal(economy.get("base")) if economy.get("base") is not None else nmck
    purchase, delivery, vat = (_decimal(economy.get(key)) for key in ("purchase", "delivery", "vat_rate"))
    plan = _decimal(economy.get("reduction"))
    good, thin = (_decimal(getattr(settings, key, None)) for key in ("roi_good_percent", "roi_thin_percent"))
    if (base is None or base <= 0 or any(value is None for value in (purchase, delivery, vat, plan, good, thin))
            or purchase < 0 or delivery < 0 or vat < 0 or vat >= 100 or thin < 0 or good <= thin
            or purchase + delivery <= 0 or not 0 <= plan <= 100):
        result["reason"] = "Нужна корректная расчётная НМЦК, себестоимость и параметры экономики."
        return result
    if nmck is not None and nmck <= 0:
        nmck = None
    max_offer = min(base, nmck) if nmck is not None else base
    lower = max(D("0"), _pct(HUNDRED * (1 - max_offer/base), ROUND_CEILING))
    if lower >= HUNDRED:
        result["reason"] = "Допустимая цена предложения не определена."
        return result

    def offer_at(discount):
        return (base * (1 - discount/HUNDRED)).quantize(CENT, rounding=ROUND_HALF_UP)

    def discount_for(price):
        return HUNDRED * (1-price/base)

    def summarize(key, label, price, discount=None):
        if price is None or price < 0:
            return None
        d = discount_for(price) if discount is None else discount
        amounts = economy_amounts(price, purchase, delivery, vat)
        r = amounts["roi"]
        allowed = 0 <= d <= 100 and price <= max_offer and price > 0
        state = "unknown" if r is None else "loss" if amounts["net_profit"] < 0 else "good" if r >= good else "thin" if r >= thin else "below"
        return {"key": key, "label": label, "price": price, "discount": _pct(d),
                "profit": amounts["net_profit"], "roi": r, "state": state, "allowed": allowed}

    def boundary(key, label, target):
        price = _price_for_roi(purchase, delivery, vat, target)
        if price is None:
            return {"key": key, "label": label, "unavailable": True}
        d = _pct(discount_for(price), ROUND_FLOOR)
        # Round down the permissible reduction, not up across the ROI boundary.
        if d < lower or price > max_offer:
            return {"key": key, "label": label, "unavailable": True, "required_price": price}
        return summarize(key, label, offer_at(d), d)

    target = boundary("target", "Целевой ROI", good)
    limit = boundary("floor", "Минимальный ROI", thin)
    zero = boundary("zero", "Безубыточность", D("0"))
    rows = []
    market_rows = {}
    if nmck is not None and stats:
        for key, label, raw in (("q1", "Рынок · умеренное снижение", charts.get("q1_value")),
                                ("market", "Рыночная медиана", stats.get("median")),
                                ("q3", "Рынок · глубокое снижение", charts.get("q3_value"))):
            d = _decimal(raw)
            if d is not None and 0 <= d <= 100:
                price = (nmck*(1-d/HUNDRED)).quantize(CENT, rounding=ROUND_HALF_UP)
                row = summarize(key, label, price)
                if row:
                    row["official_discount"] = d
                    market_rows[key] = row
                    rows.append(row)
    planned = summarize("plan", "Сохранённый план", offer_at(plan), plan)
    rows += [planned, target, limit, zero]
    market = market_rows.get("market")
    initial = market if market and market["allowed"] else planned
    initial_d = min(HUNDRED, max(lower, initial["discount"]))
    initial = summarize("preview", "Проверяемый сценарий", offer_at(initial_d), initial_d)

    # Common working-discount axis, clipped to the economically permitted domain.
    def x(d):
        return round(30 + float((min(HUNDRED, max(lower, d))-lower)/(HUNDRED-lower))*540, 2)
    segments = []
    start = lower
    for row, state in ((target, "good"), (limit, "thin"), (zero, "below")):
        end = start if row.get("unavailable") else min(HUNDRED, max(start, row["discount"]))
        if end > start:
            segments.append({"state": state, "x": x(start), "width": round(x(end)-x(start), 2)})
        start = end
    if start < HUNDRED:
        segments.append({"state": "loss", "x": x(start), "width": round(x(HUNDRED)-x(start), 2)})
    band = None
    if "q1" in market_rows and "q3" in market_rows:
        left, right = market_rows["q1"]["discount"], market_rows["q3"]["discount"]
        if right >= lower and left <= HUNDRED:
            band = {"x": x(left), "width": max(1, round(x(right)-x(left), 2))}
    coverage = None
    if nmck is not None:
        raw_discounts = [_decimal(v) for v in charts.get("discounts", [])]
        known = [d for d in raw_discounts if d is not None and 0 <= d <= 100]
        if known:
            coverage = {"count":0 if limit.get("unavailable") else sum(nmck*(1-d/HUNDRED) >= limit["price"] for d in known),
                        "total":len(known)}
    if market and market["roi"] is not None:
        message = ("При рыночной медиане достигается целевой ROI." if market["roi"] >= good else
                   "При рыночной медиане ROI ниже целевого, но выше или равен минимальному." if market["roi"] >= thin else
                   "При рыночной медиане ROI ниже минимального. Проверьте себестоимость или откажитесь от глубокого снижения.")
        if not market["allowed"]:
            message = "Рыночная цена вне доступного диапазона рабочей НМЦК."
    else:
        message = "Рыночного ориентира пока нет. Используйте финансовые границы."
    result.update(complete=True, reason="", input_warning=(input_status or {}).get("state") in {"stale", "unknown"}, base=base, nmck=nmck, corrected=nmck is not None and base != nmck,
                  good=good, thin=thin, lower=lower, max_offer=max_offer, delivery=delivery,
                  revision=economy.get("revision"), editable=bool(economy.get("editable") and not economy.get("new_estimate")),
                  plan=planned, initial=initial, target=target, floor=limit, zero=zero,
                  rows=rows, market_row=market, message=message, coverage=coverage, segments=segments, band=band,
                  median_x=x(market["discount"]) if market and lower <= market["discount"] <= 100 else None,
                  plan_x=x(plan) if lower <= plan <= 100 else None,
                  scenario_x=x(initial_d),
                  ticks=[{"position":x(lower+(HUNDRED-lower)*i/5), "label":_pct(lower+(HUNDRED-lower)*i/5)} for i in range(6)])
    return result
