"""月份工具与取整工具（全程 Decimal，显式 ROUND_HALF_UP）。"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

_MONTH_RE = re.compile(r"^(\d{4})[-.](\d{1,2})$")


def normalize_month(value: str) -> str:
    """把 'YYYY.M' / 'YYYY-MM' 统一成 'YYYY-MM'；非法格式抛 ValueError。"""
    m = _MONTH_RE.match(str(value).strip())
    if not m:
        raise ValueError("日期格式须为 YYYY-MM（也兼容 YYYY.MM）")
    year, month = int(m.group(1)), int(m.group(2))
    if not (1900 <= year <= 2200) or not (1 <= month <= 12):
        raise ValueError("日期超出有效范围")
    return f"{year:04d}-{month:02d}"


def month_to_index(month: str) -> int:
    y, m = normalize_month(month).split("-")
    return int(y) * 12 + (int(m) - 1)


def months_between(a: str, b: str) -> int:
    """返回 a → b 的月数差（b - a，可为负）。"""
    return month_to_index(b) - month_to_index(a)


def round_half_up(value: Decimal, quantum: Decimal) -> Decimal:
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def q4(value: Decimal) -> Decimal:
    return round_half_up(value, Decimal("0.0001"))


def q2(value: Decimal) -> Decimal:
    return round_half_up(value, Decimal("0.01"))


def q6(value: Decimal) -> Decimal:
    return round_half_up(value, Decimal("0.000001"))