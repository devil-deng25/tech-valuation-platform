"""专利年费 / 规费（修复旧版年费分段倒置 bug，改为表驱动分段累进）。

正确口径（按月/年累计）：
- 发明专利：1–3 年 900/年；4–6 年 1200；7–9 年 2000；10–12 年 4000；13–15 年 6000；16–20 年 8000。
- 实用新型 / 外观设计（及旧模型沿用的非发明类别）：1–3 年 600；4–5 年 900；6–8 年 1200；9–10 年 2000。
"""
from __future__ import annotations

from decimal import Decimal

from .constants import (
    ANNUAL_FEE_SCHEDULE,
    APPLICATION_FEE_INV,
    APPLICATION_FEE_NON_INV,
    CLAIM_SURCHARGE_PER_EXTRA,
    PRIORITY_FEE_PER_ITEM,
    PUBLICATION_PRINT_FEE_INV,
    REVIEW_FEE_INV,
    REVIEW_FEE_NON_INV,
    SPEC_PAGE_SURCHARGE_OVER_300,
    SPEC_PAGE_SURCHARGE_PER_EXTRA,
    SUBSTANTIVE_EXAM_FEE_INV,
)


def annual_fees(patent_type: str, years: int) -> Decimal:
    """累计年费（分段累进，元）。

    years 为申请日至基准日的年限（ceil），<=0 时返回 0；超过封顶年限按封顶计。
    """
    if years <= 0:
        return Decimal("0")
    schedule = ANNUAL_FEE_SCHEDULE["发明专利"] if patent_type == "发明专利" else ANNUAL_FEE_SCHEDULE["非发明专利"]
    total = 0
    prev_end = 0
    for end_year, rate in schedule:
        span = max(0, min(years, end_year) - prev_end)
        total += span * rate
        prev_end = end_year
        if years <= end_year:
            break
    return Decimal(total)


def spec_page_surcharge(pages: int) -> Decimal:
    """说明书附加费（元）：31–300 页 50/页，300 页以上部分 100/页（前 270 页仍按 50）。"""
    if pages <= 30:
        return Decimal("0")
    if pages > 300:
        return Decimal((pages - 300) * int(SPEC_PAGE_SURCHARGE_OVER_300) + 270 * int(SPEC_PAGE_SURCHARGE_PER_EXTRA))
    return Decimal((pages - 30) * int(SPEC_PAGE_SURCHARGE_PER_EXTRA))


def calc_patent_fee_yuan(
    achievement_type: str,
    years_since_apply: int,
    items_count: int,
    spec_pages: int,
    has_review: bool,
    agent_fee: Decimal,
) -> Decimal:
    """申请日至基准日累计应缴专利规费（元）。口径与旧版模型一致，年费 bug 已修复。"""
    is_inv = achievement_type == "发明专利"
    is_design = achievement_type == "外观设计专利"
    is_secret = achievement_type == "技术秘密"

    fee = Decimal("0")
    if not is_secret:
        fee += APPLICATION_FEE_INV if is_inv else APPLICATION_FEE_NON_INV
        if not is_design:
            if items_count > 10:
                fee += CLAIM_SURCHARGE_PER_EXTRA * (items_count - 10)
            fee += spec_page_surcharge(spec_pages)
        if is_inv:
            fee += PUBLICATION_PRINT_FEE_INV
        fee += PRIORITY_FEE_PER_ITEM * items_count
        if is_inv:
            fee += SUBSTANTIVE_EXAM_FEE_INV
        if has_review:
            fee += REVIEW_FEE_INV if is_inv else REVIEW_FEE_NON_INV
        fee += annual_fees(achievement_type, years_since_apply)
    fee += Decimal(agent_fee)
    return fee