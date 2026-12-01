"""Decimal parsing and canonical formatting shared by tools and grader.

No binary floating point is used for any value comparison.
"""

from __future__ import annotations

import re
from decimal import Decimal
from fractions import Fraction

_PLAIN_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def parse_decimal(text: object) -> Decimal | None:
    """Parse a plain fixed-point decimal string (no exponent, no NaN/Infinity).

    Surrounding whitespace is ignored. Returns ``None`` when ``text`` is not
    such a string.
    """
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not _PLAIN_DECIMAL.fullmatch(s):
        return None
    return Decimal(s)


def exact(d: Decimal) -> Fraction:
    """Exact rational value, so comparisons never round."""
    return Fraction(d)


def decimal_equal(a: str, b: str) -> bool:
    da, db = parse_decimal(a), parse_decimal(b)
    return da is not None and db is not None and exact(da) == exact(db)


def canonical(d: Decimal) -> str:
    """Fixed-point form: no sign for positives, no exponent, no trailing
    fractional zeros, negative zero written as ``0`` (§4.3)."""
    if d.is_zero():
        return "0"
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s
