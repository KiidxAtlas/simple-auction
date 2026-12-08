"""Validated postage markup ranges; decimal arithmetic for invoice amounts."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import pairwise


def number(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Enter numeric prices and percentages.") from None
    if not result.is_finite() or result < 0 or result > Decimal(1000000000):
        raise ValueError("Prices and percentages must be between 0 and 1,000,000,000.")
    return result


def validate_rules(rows) -> list[dict[str, str]]:
    if not isinstance(rows, list):
        raise TypeError("Shipping rules must be a list.")
    result = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"minimum", "maximum", "percent"}:
            raise ValueError("Each shipping rule needs minimum, maximum and percent.")
        values = {key: number(value) for key, value in row.items()}
        if values["minimum"] >= values["maximum"]:
            raise ValueError("Each upper price must be greater than its lower price.")
        for key in ("minimum", "maximum"):
            if values[key] != values[key].quantize(Decimal("0.01")):
                raise ValueError(
                    "Price boundaries may have at most two decimal places."
                )
        result.append({key: str(value) for key, value in values.items()})
    ordered = sorted(result, key=lambda row: Decimal(row["minimum"]))
    for left, right in pairwise(ordered):
        if Decimal(left["maximum"]) > Decimal(right["minimum"]):
            raise ValueError("Shipping price ranges cannot overlap.")
    return result


def quote(cost, rows) -> tuple[Decimal, Decimal | None]:
    cost = number(cost)
    if cost != cost.quantize(Decimal("0.01")):
        raise ValueError("Postage may have at most two decimal places.")
    for row in validate_rules(rows):
        if Decimal(row["minimum"]) <= cost < Decimal(row["maximum"]):
            percent = Decimal(row["percent"])
            total = cost * (1 + percent / 100)
            return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), percent
    return cost.quantize(Decimal("0.01")), None
