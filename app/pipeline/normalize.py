"""Deterministic Chinese financial value normalization."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

_AMOUNT_MULTIPLIERS = {
    "元": Decimal(1),
    "万元": Decimal(10_000),
    "亿元": Decimal(100_000_000),
}


def parse_decimal(text: str) -> Decimal:
    cleaned = text.strip().replace(",", "").replace("\uff0c", "")
    cleaned = (
        cleaned.replace("\uff08", "-").replace("(", "-").replace("\uff09", "").replace(")", "")
    )
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal: {text!r}") from exc


def normalize_amount(value: str, unit: str) -> Decimal:
    try:
        multiplier = _AMOUNT_MULTIPLIERS[unit]
    except KeyError as exc:
        raise ValueError(f"unsupported amount unit: {unit}") from exc
    return parse_decimal(value) * multiplier


def normalize_ratio(value: str) -> Decimal:
    stripped = value.strip()
    if stripped.endswith(("%", "\uff05")):
        return parse_decimal(stripped[:-1]) / Decimal(100)
    return parse_decimal(stripped)


def parse_range(text: str) -> tuple[Decimal, Decimal]:
    match = re.fullmatch(
        "\\s*([-+]?\\d[\\d,.]*)\\s*(?:\\u81F3|\\u5230|~|\\uFF5E|\\u2014|-)"
        "\\s*([-+]?\\d[\\d,.]*)\\s*",
        text,
    )
    if not match:
        raise ValueError(f"invalid interval: {text!r}")
    lower, upper = parse_decimal(match.group(1)), parse_decimal(match.group(2))
    if lower > upper:
        raise ValueError("interval lower bound exceeds upper bound")
    return lower, upper
