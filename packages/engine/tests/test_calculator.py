"""引擎主流程单元测试：公式手算、参数过期/缺失、校验、告警、XSS 清洗。"""
from __future__ import annotations

import copy
from decimal import Decimal

import pytest
from valuation_engine import (
    DataUnavailableError,
    InputValidationError,
    ValuationInput,
    calculate,
    get_default_store,
)
from valuation_engine.errors import EngineError
from valuation_engine.months import months_between, normalize_month, q4

BASE = {
    "name": "测试成果",
    "achievement_type": "发明专利",
    "acquisition_way": "自主研发",
    "transaction_purpose": "转让实施一次性定价",
    "license_type": "普通许可",
    "base_date": "2026-07",
    "apply_date": "2024-05",
    "start_date": "2023-03",
    "end_date": "2025-10",
    "life_years": 20,
    "ownership": "所有权",
    "completion_unit": "测试单位",
    "rd_expense": "560",
    "material_cost": "40",
    "travel_cost": "20",
    "depreciation": "10",
    "other_cost": "20",
    "staff_total": "260",
    "staff_count": 5,
    "staff_months": "20",
    "staff_monthly_salary": "26000",
    "contract_date": None,
    "contract_price": "0",
    "items_count": 0,
    "spec_pages": 0,
    "has_review": False,
    "agent_fee": "0",
    "implementation_times": 1,
    "planned_license_count": 1,
    "planned_plant_count": 0,
    "co_investment_total": "0",
    "co_investment_self": "0",
    "allow_stale": False,
}


def inp(**over) -> dict:
    d = copy.deepcopy(BASE)
    d.update(over)
    return d


# --------------------------------------------------------------------------- #
# 月份工具
# --------------------------------------------------------------------------- #
def test_months_normalize_and_diff():
    assert normalize_month("2026.7") == "2026-07"
    assert normalize_month("2026-07") == "2026-07"
    assert months_between("2023-03", "2026-07") == 40
    assert months_between("2026-07", "2023-03") == -40
    with pytest.raises(ValueError):
        normalize_month("2026-13")
    with pytest.raises(ValueError):
        normalize_month("202607")


# --------------------------------------------------------------------------- #
# 公式手算对照
# --------------------------------------------------------------------------- #
def test_independent_cost_path_by_hand():
    store = get_default_store()
    m = ValuationInput.model_validate(inp())

    idx_base = store.get_exact("price_index", "2026-07")
    idx_start = store.get_exact("price_index", "2023-03")
    idx_apply = store.get_exact("price_index", "2024-05")
    lpr = store.get_exact("lpr_5y", "2023-03")
    nm = store.get_exact("nuclear", "2024-05")

    used_years = 3  # 2024-05 -> 2026-07 = 26 个月 -> ceil = 3
    assert used_years == 3
    decay = Decimal("0.15")
    k1 = q4(idx_base / idx_start)
    k2 = q4(idx_base / idx_apply)
    staff_cost = Decimal("260")
    book_cost = Decimal("560") + Decimal("40") + Decimal("20") + Decimal("10") + Decimal("20") + staff_cost  # 910
    rd_cost = book_cost * k1 * k1
    patent_fee = Decimal("900") + Decimal("50") + Decimal("2500") + Decimal("2700")  # 6150（发明3年、无附加项）
    patent_cost = patent_fee * k2 / Decimal("10000")
    period = (months_between("2023-03", "2025-10") // 12) + 1  # 31 个月 -> 2 + 1 = 3
    assert period == 3
    uniform_cost = (rd_cost + patent_cost) * Decimal(period) / Decimal(2) * lpr
    fund_cost = uniform_cost
    profit = (rd_cost + patent_cost + uniform_cost) * Decimal("0.2101")
    replace_cost = rd_cost + patent_cost + fund_cost + profit
    replace_full = replace_cost * nm["convert"]
    eval_value = (replace_full * (Decimal("1") - decay)).quantize(Decimal("0.000001"))

    r = calculate(m, store)
    d = r.detail
    assert d.used_years == used_years
    assert d.decay == decay
    assert d.book_cost == book_cost
    assert d.k1 == k1 and d.k2 == k2
    assert d.rd_cost == rd_cost.quantize(Decimal("0.000001"))
    assert d.patent_fee_yuan == patent_fee
    assert d.patent_cost == patent_cost.quantize(Decimal("0.000001"))
    assert d.uniform_cost == uniform_cost.quantize(Decimal("0.000001"))
    assert d.once_cost == Decimal("0.000000")
    assert d.replace_cost == replace_cost.quantize(Decimal("0.000001"))
    assert d.eval_value == eval_value
    assert d.profit_rate == Decimal("0.2101")
    assert r.pricing.transfer == eval_value
    assert r.warnings == []  # 发明专利不触发 FEE_SCHEDULE_ASSUMPTION
    assert r.engine_version and r.data_version and r.ok is True


def test_outsourced_formula_by_hand():
    store = get_default_store()
    m = ValuationInput.model_validate(
        inp(acquisition_way="委外研发", contract_price="200", contract_date="2024-06", life_years=10)
    )
    idx_base = store.get_exact("price_index", "2026-07")
    idx_contract = store.get_exact("price_index", "2024-06")
    k = q4(idx_base / idx_contract)
    replace_cost = Decimal("200") * k
    full = replace_cost * (Decimal("1") + Decimal("0.1715"))
    eval_value = (full * (Decimal("1") - Decimal("0.30"))).quantize(Decimal("0.000001"))  # 寿命10年，已用3年 → decay=0.30

    r = calculate(m, store)
    d = r.detail
    assert d.k == k
    assert d.idx_contract == idx_contract
    assert d.replace_cost == replace_cost.quantize(Decimal("0.000001"))
    assert d.full == full.quantize(Decimal("0.000001"))
    assert d.eval_value == eval_value
    assert d.rd_cost is None and d.lpr is None
    # 委外路径始终输出转让 / 每次价格以及所选许可类型
    assert r.pricing.transfer == eval_value
    assert r.pricing.per_use == eval_value
    assert r.pricing.license_ordinary == eval_value
    # 委外合同日期未填时回退项目起始日
    m2 = inp(acquisition_way="委外研发", contract_price="100", contract_date=None, start_date="2024-01")
    r2 = calculate(m2, store)
    assert r2.detail.contract_month == "2024-01"


def test_outsourced_contract_price_required():
    with pytest.raises(InputValidationError) as ei:
        calculate(inp(acquisition_way="委外研发", contract_price="0"))
    assert ei.value.code == "E1001" and ei.value.field == "contract_price"


# --------------------------------------------------------------------------- #
# 数据新鲜度 / 缺失
# --------------------------------------------------------------------------- #
def test_stale_base_rejected_by_default():
    with pytest.raises(DataUnavailableError) as ei:
        calculate(inp(base_date="2026-12"))
    assert ei.value.code == "E2002"
    assert ei.value.field == "price_index"


def test_stale_base_allowed_explicitly_with_high_warning():
    r = calculate(inp(base_date="2026-12", allow_stale=True))
    assert r.requires_confirmation is True
    assert r.detail.base_month_used == "2026-07"
    stale = [w for w in r.warnings if w.code == "DATA_STALE"]
    assert len(stale) == 1 and stale[0].severity == "high"
    assert r.data_months_used["price_index@base"] == "2026-07"


def test_nuclear_missing_when_apply_after_latest_rejected():
    # nuclear 最新只到 2026-06；申请日 2026-07 未显式 stale → E2002
    with pytest.raises(DataUnavailableError) as ei:
        calculate(inp(base_date="2026-07", apply_date="2026-07", start_date="2024-01", end_date="2026-07"))
    assert ei.value.code == "E2002"
    assert ei.value.field == "nuclear"


def test_before_earliest_raises_missing():
    with pytest.raises(DataUnavailableError) as ei:
        calculate(inp(apply_date="2014-05", start_date="2013-12", end_date="2025-10"))
    assert ei.value.code == "E2003"
    with pytest.raises(DataUnavailableError) as ei2:
        calculate(inp(apply_date="2013-12", start_date="2014-01", end_date="2025-10"))
    assert ei2.value.code == "E2003"
    assert ei2.value.field == "price_index"


# --------------------------------------------------------------------------- #
# 业务校验
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "over,field",
    [
        ({"achievement_type": "发明专利", "life_years": 21}, "life_years"),
        ({"achievement_type": "实用新型专利", "life_years": 11}, "life_years"),
        ({"achievement_type": "外观设计专利", "life_years": 16}, "life_years"),
        ({"apply_date": "2026-08", "base_date": "2026-07"}, "apply_date"),
        ({"start_date": "2025-11", "end_date": "2025-10"}, "end_date"),
        ({"start_date": "2026-08", "end_date": "2026-09", "base_date": "2026-07"}, "start_date"),
        ({"co_investment_total": "100", "co_investment_self": "200"}, "co_investment_self"),
        ({"co_investment_total": "0", "co_investment_self": "10"}, "co_investment_total"),
    ],
)
def test_business_validation_errors(over, field):
    with pytest.raises(InputValidationError) as ei:
        calculate(inp(**over))
    assert ei.value.code == "E1002"
    assert ei.value.field == field


def test_missing_required_field_code_e1001():
    d = inp()
    d.pop("base_date")
    with pytest.raises(InputValidationError) as ei:
        calculate(d)
    assert ei.value.code == "E1001"
    assert ei.value.field == "base_date"


def test_empty_name_rejected():
    with pytest.raises(InputValidationError) as ei:
        calculate(inp(name="<b></b>"))
    assert ei.value.code == "E1001" and ei.value.field == "name"


def test_unknown_field_rejected():
    with pytest.raises(EngineError) as ei:
        calculate(inp(evil_field="x"))
    assert isinstance(ei.value, InputValidationError)


def test_xss_name_and_unit_sanitized():
    m = ValuationInput.model_validate(inp(name="<script>alert('x')</script>智能评估系统", completion_unit="<img src=x onerror=alert(1)>单位"))
    assert m.name == "alert('x')智能评估系统"
    assert m.completion_unit == "单位"
    assert "<" not in m.name and ">" not in m.name
    # 限长 200
    long_m = ValuationInput.model_validate(inp(name="<p>" + "长" * 500 + "</p>"))
    assert len(long_m.name) == 200


# --------------------------------------------------------------------------- #
# 告警
# --------------------------------------------------------------------------- #
def test_over_life_clamped_to_zero_with_high_warning():
    r = calculate(inp(achievement_type="实用新型专利", life_years=10, apply_date="2016-01", start_date="2014-01", end_date="2026-07"))
    assert r.detail.used_years == 11
    assert r.detail.decay == Decimal("1.00")
    assert r.detail.eval_value == Decimal("0")
    assert any(w.code == "ASSET_OVER_LIFE" and w.severity == "high" for w in r.warnings)
    assert r.requires_confirmation is True


def test_staff_cost_mismatch_warning():
    r = calculate(inp(staff_total="200", staff_count=5, staff_months="20", staff_monthly_salary="26000"))
    w = [w for w in r.warnings if w.code == "STAFF_COST_MISMATCH"]
    assert len(w) == 1 and w[0].severity == "medium"
    # 一致时不告警
    r2 = calculate(inp(staff_total="260", staff_count=5, staff_months="20", staff_monthly_salary="26000"))
    assert not any(w.code == "STAFF_COST_MISMATCH" for w in r2.warnings)

    # staff_total=0 时按 n×h×salary/10000 推算：6*18*30000/10000 = 324
    r3 = calculate(inp(staff_total="0", staff_count=6, staff_months="18", staff_monthly_salary="30000"))
    assert r3.detail.staff_cost == Decimal("324")


def test_legacy_non_invention_fee_types_warning():
    for t in ("软件著作权", "自主开发的新技术", "其他"):
        r = calculate(inp(achievement_type=t, life_years=10))
        w = [w for w in r.warnings if w.code == "FEE_SCHEDULE_ASSUMPTION"]
        assert len(w) == 1 and w[0].severity == "medium"
    r = calculate(inp(achievement_type="发明专利"))
    assert not any(w.code == "FEE_SCHEDULE_ASSUMPTION" for w in r.warnings)


def test_trade_secret_fee_is_agent_only():
    r = calculate(inp(achievement_type="技术秘密", life_years=10, items_count=20, spec_pages=100, has_review=True, agent_fee="3000"))
    assert r.detail.patent_fee_yuan == Decimal("3000")


def test_invention_fee_example_via_engine():
    # 申请 2023-07 → 基准 2026-07 恰好 36 个月 → 3 年；无附加项 → 900+50+2500+2700=6150
    r = calculate(inp(apply_date="2023-07", start_date="2022-07", end_date="2026-07"))
    assert r.detail.used_years == 3
    assert r.detail.patent_fee_yuan == Decimal("6150")


def test_joint_share_and_pricing_rules():
    # 共同研发 份额 300/500=0.6；转让 = eval * share
    r = calculate(inp(acquisition_way="共同研发", co_investment_total="500", co_investment_self="300"))
    assert r.pricing.share == Decimal("0.6")
    assert r.pricing.transfer == (r.detail.eval_value * Decimal("0.6")).quantize(Decimal("0.000001"))

    # 许可普通：已有 2 家实施 → eval/(2+1)
    r2 = calculate(inp(transaction_purpose="许可使用定价", license_type="普通许可", planned_license_count=3, planned_plant_count=2))
    assert r2.pricing.license_ordinary == (r2.detail.eval_value / Decimal(3)).quantize(Decimal("0.000001"))
    # 排他 → /2；独占 → eval
    r3 = calculate(inp(transaction_purpose="许可使用定价", license_type="排他许可"))
    assert r3.pricing.license_exclusive == (r3.detail.eval_value / Decimal(2)).quantize(Decimal("0.000001"))
    r4 = calculate(inp(transaction_purpose="许可使用定价", license_type="独占许可"))
    assert r4.pricing.license_sole == r4.detail.eval_value
    # 自行实施每次：eval / n
    r5 = calculate(inp(transaction_purpose="自行实施每次价格定价", implementation_times=4))
    assert r5.pricing.per_use == (r5.detail.eval_value / Decimal(4)).quantize(Decimal("0.000001"))