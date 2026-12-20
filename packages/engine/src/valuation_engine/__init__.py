"""valuation_engine — 科技成果评估·成本法确定性计算引擎（唯一计算权威）

本包从旧版单文件 HTML (v1.7) 中抽取并修复后的纯函数计算内核：
- 不依赖 DOM / 网络 / 数据库；
- 全程 Decimal，显式取整规则；
- 参数缺失 / 过期 / 越界显式告警或抛错，绝不静默兜底；
- 每一步输出可追溯的 steps，供 API / 报告 / 审计复用。
"""
from .calculator import calculate
from .constants import ENGINE_VERSION
from .errors import DataUnavailableError, EngineError, InputValidationError
from .models import (
    AchievementType,
    AcquisitionWay,
    CalculationDetail,
    CalculationResult,
    LicenseType,
    Ownership,
    PricingResult,
    Step,
    TransactionPurpose,
    ValuationInput,
    WarningItem,
)
from .params import ParamStore, get_default_store

__all__ = [
    "ENGINE_VERSION",
    "calculate",
    "ParamStore",
    "get_default_store",
    "EngineError",
    "InputValidationError",
    "DataUnavailableError",
    "ValuationInput",
    "AchievementType",
    "AcquisitionWay",
    "TransactionPurpose",
    "LicenseType",
    "Ownership",
    "CalculationResult",
    "CalculationDetail",
    "PricingResult",
    "Step",
    "WarningItem",
]