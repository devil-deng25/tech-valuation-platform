"""引擎版本与模型常量（任何公式/参数口径调整必须同步升版本号并跑黄金用例回归）。"""
from __future__ import annotations

from decimal import Decimal

ENGINE_VERSION = "cost-2026.1"

# ---- 模型口径（来自原 Excel / 旧版 JS 注释，改动需模型说明书评审）----
PROFIT_RATE_OUTSOURCED = Decimal("0.1715")  # 委外研发：2022 年报均值 17.15%
PROFIT_RATE_SELF = Decimal("0.2101")  # 自主研发 / 共同研发：2025 年报均值 21.01%

# 法定保护期上限（年）：用于输入校验，防止年限越界
LIFE_CAPS: dict[str, int] = {
    "发明专利": 20,
    "实用新型专利": 10,
    "外观设计专利": 15,
    "软件著作权": 50,
    "技术秘密": 50,
    "自主开发的新技术": 50,
    "其他": 50,
}

PATENT_TYPES = {"发明专利", "实用新型专利", "外观设计专利"}
# 沿用旧模型“非发明专利 = 实用新型费率口径”的类别（需业务确认）
LEGACY_NON_INVENTION_FEE_TYPES = {"软件著作权", "自主开发的新技术", "其他"}

# 专利年费分段累进费率表（元/年）—— 月/年累计见 patent_fees.annual_fees
ANNUAL_FEE_SCHEDULE: dict[str, list[tuple[int, int]]] = {
    "发明专利": [(3, 900), (6, 1200), (9, 2000), (12, 4000), (15, 6000), (20, 8000)],
    "非发明专利": [(3, 600), (5, 900), (8, 1200), (10, 2000)],
}

# 专利规费（元）—— 沿用旧版模型口径
APPLICATION_FEE_INV = Decimal("900")
APPLICATION_FEE_NON_INV = Decimal("500")
PUBLICATION_PRINT_FEE_INV = Decimal("50")
SUBSTANTIVE_EXAM_FEE_INV = Decimal("2500")
CLAIM_SURCHARGE_PER_EXTRA = Decimal("150")  # 从第 11 项起
SPEC_PAGE_SURCHARGE_PER_EXTRA = Decimal("50")  # 31–300 页
SPEC_PAGE_SURCHARGE_OVER_300 = Decimal("100")  # 300 页以上部分
PRIORITY_FEE_PER_ITEM = Decimal("80")
REVIEW_FEE_INV = Decimal("1000")
REVIEW_FEE_NON_INV = Decimal("300")

# 取整常量
ROUND_4 = Decimal("0.0001")
ROUND_2 = Decimal("0.01")
ROUND_6 = Decimal("0.000001")

# 数值上限（万元），防止异常大值
MAX_AMOUNT_WAN = Decimal("1000000")
MAX_PAGES = 2000
MAX_ITEMS = 500