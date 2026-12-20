"""专利年费分段累进与规费计算单元测试（覆盖旧版 v1.7 年费倒置 bug 的全部错误点）。"""
from __future__ import annotations

from decimal import Decimal

import pytest
from valuation_engine.patent_fees import annual_fees, calc_patent_fee_yuan, spec_page_surcharge


@pytest.mark.parametrize(
    "years,expected",
    [
        (0, 0), (1, 900), (3, 2700),
        (4, 3900), (5, 5100), (6, 6300),          # 旧版：f=4 错=5100，f=5 错=3900，f=6 正确
        (7, 8300), (8, 10300), (9, 12300),        # 旧版：f=7/8 错为 10300/8300
        (10, 16300), (11, 20300), (12, 24300),    # 旧版：f=10/11 倒置
        (13, 30300), (14, 36300), (15, 42300),    # 旧版：f=13/14 倒置
        (16, 50300), (17, 58300), (18, 66300), (19, 74300), (20, 82300),  # 旧版：16~19 错乱
        (25, 82300),  # 超过 20 年按封顶
    ],
)
def test_annual_fees_invention(years, expected):
    assert annual_fees("发明专利", years) == Decimal(expected)


@pytest.mark.parametrize(
    "ptype,years,expected",
    [
        ("实用新型专利", 0, 0),
        ("实用新型专利", 3, 1800),
        ("实用新型专利", 4, 2700),
        ("实用新型专利", 5, 3600),
        ("实用新型专利", 6, 4800),   # 旧版：6000（错）
        ("实用新型专利", 7, 6000),   # 旧版：4800（错）
        ("实用新型专利", 8, 7200),   # 旧版：9200（错）
        ("实用新型专利", 9, 9200),
        ("实用新型专利", 10, 11200),
        ("实用新型专利", 12, 11200),
        ("外观设计专利", 6, 4800),
        ("外观设计专利", 10, 11200),
    ],
)
def test_annual_fees_non_invention(ptype, years, expected):
    assert annual_fees(ptype, years) == Decimal(expected)


@pytest.mark.parametrize(
    "pages,expected",
    [(0, 0), (30, 0), (31, 50), (300, 13500), (301, 13600), (320, 15500), (350, 18500)],
)
def test_spec_page_surcharge(pages, expected):
    assert spec_page_surcharge(pages) == Decimal(expected)


def test_patent_fee_invention_full_example():
    # 发明：申请费900 + 公布印刷50 + 权利要求附加费 150*(15-10)=750 + 说明书附加费 50*(40-30)=500
    #      + 优先权/申请项数 80*15=1200 + 实审2500 + 复审1000 + 年费3年2700 + 代理费5000 = 14600
    fee = calc_patent_fee_yuan("发明专利", 3, 15, 40, True, Decimal("5000"))
    assert fee == Decimal("14600")


def test_patent_fee_design_skips_claim_and_page_surcharge():
    # 外观：申请费500 + 优先权 80*15=1200 + 复审300 + 年费3年1800 + 代理费1500 = 5300
    fee = calc_patent_fee_yuan("外观设计专利", 3, 15, 100, True, Decimal("1500"))
    assert fee == Decimal("5300")


def test_patent_fee_trade_secret_only_agent():
    fee = calc_patent_fee_yuan("技术秘密", 5, 20, 100, True, Decimal("3000"))
    assert fee == Decimal("3000")