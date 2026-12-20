"""输入/输出数据模型（Pydantic v2）。

约定：
- 所有金额单位为「万元」，规费/月薪类字段单位为「元」，字段名已体现；
- 金额/系数均为 Decimal，序列化为字符串以避免浮点误差；
- 输入采用 extra="forbid"，任何未知字段直接拒绝，避免静默忽略。
"""
from __future__ import annotations

import re
from decimal import Decimal
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .constants import MAX_AMOUNT_WAN, MAX_ITEMS, MAX_PAGES
from .months import normalize_month

_TAG_RE = re.compile(r"<[^>]*>")


def sanitize_text(value: str, max_len: int = 200) -> str:
    """去除 HTML 标签与尖括号，限长 200，防 XSS / 溢出。"""
    s = _TAG_RE.sub("", str(value))
    s = s.replace("<", "").replace(">", "").strip()
    return s[:max_len]


class AchievementType(str, Enum):
    invention = "发明专利"
    utility = "实用新型专利"
    design = "外观设计专利"
    trade_secret = "技术秘密"
    software_copyright = "软件著作权"
    self_developed_new_tech = "自主开发的新技术"
    other = "其他"


class AcquisitionWay(str, Enum):
    independent = "自主研发"
    joint = "共同研发"
    outsourced = "委外研发"


class TransactionPurpose(str, Enum):
    transfer = "转让实施一次性定价"
    per_use = "自行实施每次价格定价"
    license = "许可使用定价"


class LicenseType(str, Enum):
    ordinary = "普通许可"
    exclusive = "排他许可"
    sole = "独占许可"


class Ownership(str, Enum):
    owned = "所有权"
    usage = "使用权"


class ValuationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # ---- 成果基本信息 ----
    name: str
    achievement_type: AchievementType
    acquisition_way: AcquisitionWay
    transaction_purpose: TransactionPurpose
    license_type: LicenseType = LicenseType.ordinary
    base_date: str  # 评估基准日 YYYY-MM
    apply_date: str  # 专利申请日 / 成果形成日
    start_date: str  # 项目起始日
    end_date: str  # 项目结束日
    life_years: int = Field(default=20, ge=1, le=50)
    ownership: Ownership = Ownership.owned
    completion_unit: str = ""

    # ---- 成本项（万元）----
    rd_expense: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)
    material_cost: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)
    travel_cost: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)
    depreciation: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)
    other_cost: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)
    staff_total: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)  # 人员人工合计（万元）

    # ---- 人员明细（用于交叉核验 staff_total）----
    staff_count: int = Field(default=0, ge=0, le=1_000_000)  # 人数 n
    staff_months: Decimal = Field(default=Decimal("0"), ge=0, le=1_000_000)  # 工时 h（人月）
    staff_monthly_salary: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)  # 月薪（元）

    # ---- 委外研发 ----
    contract_date: Optional[str] = None
    contract_price: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)

    # ---- 专利规费相关 ----
    items_count: int = Field(default=0, ge=0, le=MAX_ITEMS)  # 申请项数（沿用旧表单口径）
    spec_pages: int = Field(default=0, ge=0, le=MAX_PAGES)  # 说明书页数
    has_review: bool = False  # 是否请求实质审查/复审
    agent_fee: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)  # 代理费（元）

    # ---- 定价 ----
    implementation_times: int = Field(default=1, ge=1, le=1_000_000)  # 自行实施次数 n
    planned_license_count: int = Field(default=1, ge=1, le=1_000_000)  # 拟许可家数
    planned_plant_count: int = Field(default=0, ge=0, le=1_000_000)  # 已实施家数 plants
    co_investment_total: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)  # 共同研发总投入
    co_investment_self: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_AMOUNT_WAN)  # 本单位投入

    # ---- 数据新鲜度策略 ----
    allow_stale: bool = False  # 显式允许使用过期参数（会输出 high 级警告并要求确认）

    @field_validator("base_date", "apply_date", "start_date", "end_date", mode="before")
    @classmethod
    def _v_month(cls, v):
        return normalize_month(v)

    @field_validator("contract_date", mode="before")
    @classmethod
    def _v_contract_month(cls, v):
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return normalize_month(v)

    @field_validator("name", mode="before")
    @classmethod
    def _v_name(cls, v):
        if v is None:
            return ""
        return sanitize_text(v, 200)

    @field_validator("completion_unit", mode="before")
    @classmethod
    def _v_unit(cls, v):
        if v is None:
            return ""
        return sanitize_text(v, 200)


class WarningItem(BaseModel):
    code: str
    severity: Literal["low", "medium", "high"]
    message: str
    field: Optional[str] = None


class Step(BaseModel):
    key: str
    label: str
    formula: str = ""
    value: Decimal
    unit: str = "万元"


class CalculationDetail(BaseModel):
    """全部中间量（评估值 + 各步骤对齐校验都基于此模型）。"""

    # 通用
    used_years: int
    life_years: int
    decay: Decimal
    profit_rate: Decimal
    eval_value: Decimal
    idx_base: Decimal
    base_month_used: str

    # 成本法路径（委外时为空）
    staff_cost: Optional[Decimal] = None
    book_cost: Optional[Decimal] = None
    idx_start: Optional[Decimal] = None
    k1: Optional[Decimal] = None
    rd_cost: Optional[Decimal] = None
    patent_fee_yuan: Optional[Decimal] = None
    idx_apply: Optional[Decimal] = None
    k2: Optional[Decimal] = None
    patent_cost: Optional[Decimal] = None
    lpr: Optional[Decimal] = None
    lpr_month_used: Optional[str] = None
    period: Optional[int] = None
    once_cost: Optional[Decimal] = None
    uniform_cost: Optional[Decimal] = None
    fund_cost: Optional[Decimal] = None
    profit: Optional[Decimal] = None
    replace_cost: Optional[Decimal] = None
    coef_name: Optional[str] = None
    coef: Optional[Decimal] = None
    coef_month_used: Optional[str] = None
    replace_full: Optional[Decimal] = None

    # 委外路径
    contract_month: Optional[str] = None
    idx_contract: Optional[Decimal] = None
    k: Optional[Decimal] = None
    full: Optional[Decimal] = None


class PricingResult(BaseModel):
    share: Decimal
    transfer: Optional[Decimal] = None
    per_use: Optional[Decimal] = None
    license_ordinary: Optional[Decimal] = None
    license_exclusive: Optional[Decimal] = None
    license_sole: Optional[Decimal] = None


class CalculationResult(BaseModel):
    ok: bool = True
    engine_version: str
    data_version: str
    detail: CalculationDetail
    pricing: PricingResult
    steps: list[Step]
    warnings: list[WarningItem] = Field(default_factory=list)
    requires_confirmation: bool = False
    data_months_used: dict[str, str] = Field(default_factory=dict)