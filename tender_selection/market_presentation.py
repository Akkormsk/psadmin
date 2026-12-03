"""Read-only charts for the existing market sample; no new selection or forecast."""
from __future__ import annotations

from collections import Counter
from math import ceil, floor, isfinite
from statistics import median


def _number(value):
    try:
        value = float(value)
        return value if isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _fmt(value):
    return f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _quantile(sorted_values, fraction):
    index = (len(sorted_values) - 1) * fraction
    left, right = floor(index), ceil(index)
    return sorted_values[left] + (sorted_values[right] - sorted_values[left]) * (index - left)


def market_charts(matches, tender):
    """All matched observations, not just the examples shown below the chart."""
    observations = [(row, _number(row.discount_pct)) for row in matches]
    observations = [(row, d) for row, d in observations if d is not None]
    values = sorted(d for _, d in observations)
    if not values:
        return None
    lo, hi = floor(min(0, values[0]) / 10) * 10, ceil(max(10, values[-1]) / 10) * 10
    if hi <= lo:
        hi = lo + 10
    bins = min(12, max(1, ceil((hi-lo)/10)))
    step = (hi-lo)/bins
    counts = [0]*bins
    for d in values:
        counts[min(bins-1, max(0, floor((d-lo)/step)))] += 1
    x0, x1, top, bottom = 56, 580, 28, 184

    def x_discount(d):
        return round(x0 + (d-lo)/(hi-lo)*(x1-x0))

    def y_discount(d):
        return round(bottom-(d-lo)/(hi-lo)*(bottom-top))

    bar_max = max(counts)
    bars = []
    for i, count in enumerate(counts):
        left, right = x_discount(lo+i*step), x_discount(lo+(i+1)*step)
        height = round(count/bar_max*(bottom-top-12))
        bars.append({"x": left+2, "width": max(1,right-left-4),
                     "y": bottom-height, "height": height, "count": count,
                     "label": _fmt(lo+i*step)+"–"+_fmt(lo+(i+1)*step),
                     "center": round((left+right)/2)})
    discount_ticks = [{"position": y_discount(lo+(hi-lo)*i/5),
                       "label": _fmt(lo+(hi-lo)*i/5)} for i in range(6)]
    customer = getattr(tender, "customer_inn", "") or ""

    def scatter(field, current=None):
        records = []
        for row, d in observations:
            v = _number(getattr(row, field, None))
            if v is None or v <= 0 or (field == "participants_count" and v != int(v)):
                continue
            records.append((v, d, bool(customer and row.customer_inn == customer)))
        if not records:
            return {"count": 0, "missing": len(values)}
        upper = max([v for v, _, _ in records] + ([current] if current is not None and current > 0 else []))
        if field == "participants_count":
            scale = 1 if upper <= 8 else ceil(upper/6)
            limit = max(1, ceil(upper/scale)*scale)
            ticks = list(range(0, int(limit)+1, int(scale)))
            labels = [str(t) for t in ticks]
        else:
            limit = upper
            ticks = [limit*i/5 for i in range(6)]
            labels = [_fmt(t/1000000) for t in ticks]
        def x(v):
            return round(x0+v/limit*(x1-x0))
        grouped = Counter((v,d,same) for v,d,same in records)
        points = [{"x": x(v), "y": y_discount(d), "same_customer": same,
                   "radius": min(10, 4+round((n-1)**.5)),
                   "label": (_fmt(v/1000000)+" млн ₽" if field=="nmck" else _fmt(v)+" уч."),
                   "discount": _fmt(d), "count": n}
                  for (v,d,same),n in sorted(grouped.items(),key=lambda item:item[0][2])]
        return {"count": len(records), "missing": len(values)-len(records), "points": points,
                "ticks": [{"position":x(t), "label":label} for t,label in zip(ticks,labels)],
                "current_x": x(current) if current is not None and current>0 else None,
                "has_current": current is not None and current>0}

    q1, q3 = _quantile(values,.25), _quantile(values,.75)
    return {"count": len(values), "discounts": values, "q1_value": q1, "q3_value": q3, "bars": bars, "median_x":x_discount(median(values)),
            "median_y":y_discount(median(values)), "median_exact":_fmt(median(values)),
            "count_max":bar_max,"count_mid":ceil(bar_max/2),
            "count_mid_y": round(bottom-ceil(bar_max/2)/bar_max*(bottom-top-12)),
            "discount_ticks":discount_ticks, "q1":_fmt(q1), "q3":_fmt(q3),
            "price":scatter("nmck", _number(getattr(tender,"max_price",None))),
            "participants":scatter("participants_count"),
            "same_customer_count":sum(bool(customer and row.customer_inn==customer) for row,_ in observations)}
