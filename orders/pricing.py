"""Direct-order pricing. No tender models, settings, or calculation modes."""
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional

CENT = Decimal("0.01")
PERCENT = Decimal("100")
DEFAULT_VAT = Decimal("5")
COEFFICIENT_UNIT = Decimal("0.0001")
ZERO = Decimal("0")


def number(value):
    if value is None or isinstance(value, bool):
        raise ValueError("Expected a finite nonnegative number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Expected a finite nonnegative number") from exc
    if not result.is_finite() or result < ZERO:
        raise ValueError("Expected a finite nonnegative number")
    return result


def money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class LinePrice:
    quantity: Optional[Decimal]
    unit_cost: Optional[Decimal]
    manual_unit_price: Optional[Decimal] = None
    fixed_unknown: bool = False

    def __post_init__(self):
        for key in ("quantity", "unit_cost", "manual_unit_price"):
            value = getattr(self, key)
            if value is not None:
                object.__setattr__(self, key, number(value))

    def sale_unit(self, coefficient):
        coefficient = number(coefficient)
        if self.manual_unit_price is not None:
            return money(self.manual_unit_price)
        if self.fixed_unknown or self.unit_cost is None:
            return None
        return money(self.unit_cost * coefficient)

    def reset(self):
        # Never discard a fixed price when automatic pricing is impossible.
        return replace(self, manual_unit_price=None, fixed_unknown=False) if self.unit_cost is not None else self


def apply_to_all(lines):
    return tuple(line.reset() for line in lines)


def total_known(values):
    values = tuple(values)
    return sum(values, ZERO) if values and all(v is not None for v in values) else None


def line_amounts(quantity, cost, price, *, manual):
    return {
        "sale_unit": price,
        "sale_total": money(price * quantity) if price is not None and quantity is not None else None,
        "cost_total": money(cost * quantity) if cost is not None and quantity is not None else None,
        "coefficient": (price / cost).quantize(COEFFICIENT_UNIT, rounding=ROUND_HALF_UP)
        if manual and price is not None and cost else None,
        "is_manual": manual,
    }


def calculate_order(lines, coefficient, vat_rate=DEFAULT_VAT, delivery=ZERO, extra_expenses=ZERO):
    """Sale prices include VAT; costs are expense amounts actually entered.

    A missing cost is unknown, not zero. Order-wide expenses are counted once.
    This function prices new/edited orders; historical snapshots must not be
    silently recalculated during migration or read-only access.
    """
    coefficient, vat_rate = number(coefficient), number(vat_rate)
    if vat_rate > PERCENT:
        raise ValueError("VAT rate exceeds 100 percent")
    delivery, extra_expenses = money(number(delivery)), money(number(extra_expenses))
    rows = [
        line_amounts(line.quantity, line.unit_cost, line.sale_unit(coefficient),
                     manual=line.fixed_unknown or line.manual_unit_price is not None)
        for line in lines
    ]
    sale = total_known(row["sale_total"] for row in rows)
    products = total_known(row["cost_total"] for row in rows)
    cost = None if products is None else products + delivery + extra_expenses
    net = None if sale is None else money(sale / (1 + vat_rate / PERCENT))
    return rows, {
        "product_cost": products,
        "delivery": delivery,
        "extra_expenses": extra_expenses,
        "total_cost": cost,
        "sale_total": sale,
        "revenue_ex_vat": net,
        "vat": None if net is None else sale - net,
        "profit": None if net is None or cost is None else net - cost,
    }
