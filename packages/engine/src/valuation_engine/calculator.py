"""成本法评估引擎主流程。

两条路径（与旧版 v1.7 口径一致，仅修复缺陷并显式化风险）：
1. 委外研发：合同价格路径（价格指数修正 → 加合理利润 → 衰减）。
2. 自主研发 / 共同研发：历史成本路径（账面成本 → 研发成本 k1² → 专利规费×k2 →
   LPR 资金成本 → 合理利润 → 技术交易修正系数 → 衰减）。

所有参数查询均为「精确月份」；基准月/申请月超出参数覆盖时默认拒绝（E2002），
仅当调用方显式 allow_stale=true 时才按最新生效月计算并输出 high 级 DATA_STALE 警告。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from pydantic import ValidationError

from .constants import (
    ENGINE_VERSION,
    LEGACY_NON_INVENTION_FEE_TYPES,
    LIFE_CAPS,
    PROFIT_RATE_OUTSOURCED,
    PROFIT_RATE_SELF,
)
from .errors import DataUnavailableError, InputValidationError
from .models import (
    AcquisitionWay,
    CalculationDetail,
    CalculationResult,
    LicenseType,
    PricingResult,
    Step,
    TransactionPurpose,
    ValuationInput,
    WarningItem,
)
from .months import months_between, q2, q4, q6
from .params import ParamStore, get_default_store
from .patent_fees import calc_patent_fee_yuan

_I = AcquisitionWay.independent
_O = AcquisitionWay.outsourced
_T = TransactionPurpose


# --------------------------------------------------------------------------- #
# 输入归一与业务校验
# --------------------------------------------------------------------------- #
def _coerce_input(inp: ValuationInput | dict) -> ValuationInput:
    if isinstance(inp, ValuationInput):
        return inp
    if isinstance(inp, dict):
        try:
            return ValuationInput.model_validate(inp)
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(x) for x in first.get("loc", [])) or None
            code = "E1001" if first.get("type") == "missing" else "E1002"
            raise InputValidationError(f"输入校验失败：{loc + '：' if loc else ''}{first.get('msg')}", field=loc, code=code) from exc
    raise InputValidationError("输入必须为对象或 ValuationInput", code="E1002")


def _validate_business(m: ValuationInput) -> None:
    if not m.name:
        raise InputValidationError("成果名称必填", field="name", code="E1001")
    if months_between(m.apply_date, m.base_date) < 0:
        raise InputValidationError("申请日期不能晚于评估基准日", field="apply_date")
    if months_between(m.start_date, m.end_date) < 0:
        raise InputValidationError("项目结束日期不能早于项目起始日期", field="end_date")
    if months_between(m.start_date, m.base_date) < 0:
        raise InputValidationError("项目起始日期不能晚于评估基准日", field="start_date")

    cap = LIFE_CAPS[m.achievement_type.value]
    if m.life_years > cap:
        raise InputValidationError(
            f"经济寿命 {m.life_years} 年超过「{m.achievement_type.value}」法定上限 {cap} 年",
            field="life_years",
        )

    if m.acquisition_way == AcquisitionWay.outsourced:
        if m.contract_date and months_between(m.contract_date, m.base_date) < 0:
            raise InputValidationError("合同日期不能晚于评估基准日", field="contract_date")
        if m.contract_price <= 0:
            raise InputValidationError("委外研发须填写大于 0 的合同价格", field="contract_price", code="E1001")

    if m.co_investment_self > m.co_investment_total and m.co_investment_total > 0:
        raise InputValidationError("本单位投入不能大于共同研发总投入", field="co_investment_self")
    if m.co_investment_total == 0 and m.co_investment_self > 0:
        raise InputValidationError("填写本单位投入前须填写共同研发总投入", field="co_investment_total")


# --------------------------------------------------------------------------- #
# 参数查询（精确月份 / 显式 stale）
# --------------------------------------------------------------------------- #
def _lookup(
    store: ParamStore,
    dataset: str,
    month: str,
    allow_stale: bool,
    warnings: list[WarningItem],
    months_used: dict[str, str],
    label: str,
    key: str,
):
    earliest, latest = store.available_range(dataset)
    used_month = month
    if month < earliest:
        raise DataUnavailableError(
            f"{label}（{month}）早于参数 {dataset} 最早覆盖月 {earliest}，无法计算",
            field=dataset,
            code="E2003",
            details={"dataset": dataset, "month": month, "available": [earliest, latest]},
        )
    if month > latest:
        if not allow_stale:
            raise DataUnavailableError(
                f"参数 {dataset} 数据过期：{label}为 {month}，最新生效月为 {latest}。"
                "请更新参数数据，或显式设置 allow_stale=true（将记录 high 级告警并需人工确认）。",
                field=dataset,
                code="E2002",
                details={"dataset": dataset, "month": month, "latest": latest},
            )
        warnings.append(
            WarningItem(
                code="DATA_STALE",
                severity="high",
                field=dataset,
                message=f"{label} {month} 晚于参数 {dataset} 最新生效月 {latest}，已按 {latest} 生效值计算，须人工确认",
            )
        )
        used_month = latest
    val = store.get_exact(dataset, used_month)
    months_used[key] = used_month
    return val


def _decay_of(used_years: int, life_years: int) -> Decimal:
    return q2(Decimal(used_years) / Decimal(life_years))


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def calculate(inp: ValuationInput | dict, store: Optional[ParamStore] = None) -> CalculationResult:
    m = _coerce_input(inp)
    store = store or get_default_store()
    _validate_business(m)

    warnings: list[WarningItem] = []
    months_used: dict[str, str] = {}
    steps: list[Step] = []

    def add_step(key: str, label: str, value: Decimal, unit: str = "万元", formula: str = "") -> None:
        steps.append(Step(key=key, label=label, formula=formula, value=value, unit=unit))

    def p(dataset: str, month: str, label: str, key: str):
        return _lookup(store, dataset, month, m.allow_stale, warnings, months_used, label, key)

    used_months = months_between(m.apply_date, m.base_date)
    used_years = max(0, -(-used_months // 12))  # ceil for non-negative
    decay = _decay_of(used_years, m.life_years)
    if used_years > m.life_years:
        warnings.append(
            WarningItem(
                code="ASSET_OVER_LIFE",
                severity="high",
                field="life_years",
                message=f"自申请日已使用 {used_years} 年，超过经济寿命 {m.life_years} 年，衰减率按 1 封顶，评估价值为 0",
            )
        )
        decay = Decimal("1.00")

    idx_base = p("price_index", m.base_date, "评估基准日", "price_index@base")

    detail_kwargs: dict = {
        "used_years": used_years,
        "life_years": m.life_years,
        "decay": decay,
        "eval_value": Decimal("0"),
        "idx_base": idx_base,
        "base_month_used": months_used["price_index@base"],
    }

    # ---------------------------- 定价份额 ---------------------------- #
    share = (
        q6(m.co_investment_self / m.co_investment_total)
        if m.co_investment_total > 0
        else Decimal("1.000000")
    )

    if m.acquisition_way == AcquisitionWay.outsourced:
        profit_rate = PROFIT_RATE_OUTSOURCED
        contract_month = m.contract_date or m.start_date
        idx_contract = p("price_index", contract_month, "合同月份", "price_index@contract")
        k = q4(idx_base / idx_contract)
        replace_cost = m.contract_price * k
        full = replace_cost * (Decimal("1") + profit_rate)
        eval_value = q6(full * (Decimal("1") - decay))

        detail_kwargs.update(
            profit_rate=profit_rate,
            eval_value=eval_value,
            contract_month=contract_month,
            idx_contract=idx_contract,
            k=k,
            replace_cost=q6(replace_cost),
            full=q6(full),
        )

        add_step("contract_price", "合同价格", q6(m.contract_price), "万元")
        add_step("idx_contract", "合同月份价格指数", idx_contract, "指数")
        add_step("idx_base", "评估基准日价格指数", idx_base, "指数")
        add_step("k", "价格指数修正系数 k = 基准日指数 / 合同月指数", k, "系数")
        add_step("replace_cost", "重置成本 = 合同价格 × k", q6(replace_cost), "万元")
        add_step("full", f"含合理利润重置全价 = 重置成本 × (1 + {profit_rate})", q6(full), "万元")
        add_step("decay", "衰减率 = 已使用年限 / 经济寿命（保留 2 位）", decay, "系数")
        add_step("eval_value", "评估价值 = 重置全价 × (1 − 衰减率)", eval_value, "万元")

    else:
        profit_rate = PROFIT_RATE_SELF

        # 1) 人工成本：合计优先，否则 人数 × 工时（人月） × 月薪（元） / 10000
        computed_staff = q6(m.staff_count * m.staff_months * m.staff_monthly_salary / Decimal("10000"))
        if m.staff_total > 0:
            staff_cost = q6(m.staff_total)
            if computed_staff > 0:
                diff = abs(m.staff_total - computed_staff) / computed_staff
                if diff > Decimal("0.05"):
                    warnings.append(
                        WarningItem(
                            code="STAFF_COST_MISMATCH",
                            severity="medium",
                            field="staff_total",
                            message=(
                                f"人员人工合计 {m.staff_total} 万元与「人数×工时×月薪」推算值 {computed_staff} 万元"
                                f"偏差 {diff * 100:.1f}% (>5%)，请核对"
                            ),
                        )
                    )
        elif computed_staff > 0:
            staff_cost = computed_staff
        else:
            staff_cost = Decimal("0.000000")

        book_cost = (
            m.rd_expense + m.material_cost + m.travel_cost + m.depreciation + m.other_cost + staff_cost
        )

        # 2) 研发成本
        idx_start = p("price_index", m.start_date, "项目起始月", "price_index@start")
        k1 = q4(idx_base / idx_start)
        rd_cost = book_cost * k1 * k1

        # 3) 专利规费与专利费用
        patent_fee_yuan = calc_patent_fee_yuan(
            m.achievement_type.value, used_years, m.items_count, m.spec_pages, m.has_review, m.agent_fee
        )
        idx_apply = p("price_index", m.apply_date, "申请月份", "price_index@apply")
        k2 = q4(idx_base / idx_apply)
        patent_cost = patent_fee_yuan * k2 / Decimal("10000")

        if m.achievement_type.value in LEGACY_NON_INVENTION_FEE_TYPES:
            warnings.append(
                WarningItem(
                    code="FEE_SCHEDULE_ASSUMPTION",
                    severity="medium",
                    field="achievement_type",
                    message=(
                        f"「{m.achievement_type.value}」沿用旧模型口径：按非发明专利（实用新型费率表）计规费与年费，"
                        "请业务确认是否适用"
                    ),
                )
            )

        # 4) 资金成本（LPR 5 年期以上，起始月）
        lpr = p("lpr_5y", m.start_date, "项目起始月", "lpr_5y@start")
        period = max(1, months_between(m.start_date, m.end_date) // 12 + 1)
        base_cost = rd_cost + patent_cost
        if period <= 1:
            once_cost = base_cost * lpr * period
            uniform_cost = Decimal("0")
        else:
            once_cost = Decimal("0")
            uniform_cost = base_cost * Decimal(period) / Decimal("2") * lpr
        fund_cost = once_cost + uniform_cost

        # 5) 合理利润与重置成本
        profit = (rd_cost + patent_cost + uniform_cost) * profit_rate
        replace_cost = rd_cost + patent_cost + fund_cost + profit

        # 6) 技术交易修正系数
        nm = p("nuclear", m.apply_date, "申请月份", "nuclear@apply")
        coef_name = "license" if m.transaction_purpose == TransactionPurpose.license else "convert"
        coef = nm[coef_name]
        replace_full = replace_cost * coef
        eval_value = q6(replace_full * (Decimal("1") - decay))

        detail_kwargs.update(
            profit_rate=profit_rate,
            eval_value=eval_value,
            staff_cost=staff_cost,
            book_cost=q6(book_cost),
            idx_start=idx_start,
            k1=k1,
            rd_cost=q6(rd_cost),
            patent_fee_yuan=q6(patent_fee_yuan),
            idx_apply=idx_apply,
            k2=k2,
            patent_cost=q6(patent_cost),
            lpr=lpr,
            lpr_month_used=months_used["lpr_5y@start"],
            period=period,
            once_cost=q6(once_cost),
            uniform_cost=q6(uniform_cost),
            fund_cost=q6(fund_cost),
            profit=q6(profit),
            replace_cost=q6(replace_cost),
            coef_name=coef_name,
            coef=coef,
            coef_month_used=months_used["nuclear@apply"],
            replace_full=q6(replace_full),
        )

        add_step("staff_cost", "人员人工成本", staff_cost, "万元", "合计优先，否则 人数 × 工时(人月) × 月薪(元) / 10000")
        add_step("book_cost", "账面历史成本", q6(book_cost), "万元", "研发费 + 材料 + 差旅 + 折旧 + 其他 + 人员人工")
        add_step("idx_base", "评估基准日价格指数", idx_base, "指数")
        add_step("idx_start", "项目起始月价格指数", idx_start, "指数")
        add_step("k1", "起始月修正系数 k1 = 基准日指数 / 起始月指数", k1, "系数")
        add_step("rd_cost", "研发成本（重置）= 账面历史成本 × k1²", q6(rd_cost), "万元")
        add_step("patent_fee_yuan", "专利规费（申请日至基准日累计）", q6(patent_fee_yuan), "元")
        add_step("idx_apply", "申请月份价格指数", idx_apply, "指数")
        add_step("k2", "申请月修正系数 k2 = 基准日指数 / 申请月指数", k2, "系数")
        add_step("patent_cost", "专利费用（万元）= 规费(元) × k2 / 10000", q6(patent_cost), "万元")
        add_step("lpr", "5 年期以上 LPR（项目起始月）", lpr, "利率")
        add_step("once_cost", "一次性投入资金成本", q6(once_cost), "万元", "周期 ≤ 1 年：基数 × LPR × 周期")
        add_step("uniform_cost", "均匀投入资金成本", q6(uniform_cost), "万元", "周期 > 1 年：基数 × 周期 / 2 × LPR")
        add_step("fund_cost", "资金成本合计", q6(fund_cost), "万元")
        add_step("profit", f"合理利润 = (研发成本 + 专利费用 + 均匀投入资金成本) × {profit_rate}", q6(profit), "万元")
        add_step("replace_cost", "重置成本 = 研发成本 + 专利费用 + 资金成本 + 合理利润", q6(replace_cost), "万元")
        add_step("coef", f"技术交易修正系数（{coef_name}，申请月）", coef, "系数")
        add_step("replace_full", "重置全价 = 重置成本 × 技术交易修正系数", q6(replace_full), "万元")
        add_step("decay", "衰减率 = 已使用年限 / 经济寿命（保留 2 位）", decay, "系数")
        add_step("eval_value", "评估价值 = 重置全价 × (1 − 衰减率)", eval_value, "万元")

    # ---------------------------- 定价 ---------------------------- #
    pricing = _price(m, eval_value, share)

    if m.acquisition_way == AcquisitionWay.joint and m.co_investment_total == 0:
        warnings.append(
            WarningItem(
                code="JOINT_SHARE_DEFAULT",
                severity="low",
                field="co_investment_total",
                message="共同研发未填写共同研发总投入，评估价值份额按 100% 计",
            )
        )

    detail = CalculationDetail(**detail_kwargs)
    return CalculationResult(
        ok=True,
        engine_version=ENGINE_VERSION,
        data_version=store.data_version,
        detail=detail,
        pricing=pricing,
        steps=steps,
        warnings=warnings,
        requires_confirmation=any(w.severity == "high" for w in warnings),
        data_months_used=months_used,
    )


def _price(m: ValuationInput, eval_value: Decimal, share: Decimal) -> PricingResult:
    """定价口径与旧版 pricing() 完全一致。"""
    n = m.implementation_times
    lc = m.planned_license_count
    pl = m.planned_plant_count

    def lic_ordinary() -> Decimal:
        return q6(eval_value / Decimal(pl + 1)) if pl > 0 else q6(eval_value / Decimal(lc))

    if m.acquisition_way == AcquisitionWay.outsourced:
        return PricingResult(
            share=share,
            transfer=eval_value,
            per_use=q6(eval_value / Decimal(n)),
            license_ordinary=lic_ordinary() if m.license_type == LicenseType.ordinary else None,
            license_exclusive=q6(eval_value / Decimal("2")) if m.license_type == LicenseType.exclusive else None,
            license_sole=eval_value if m.license_type == LicenseType.sole else None,
        )

    transfer = per_use = lic_n = lic_ex = lic_sole = None
    if m.transaction_purpose == _T.transfer:
        transfer = q6(eval_value * share)
    elif m.transaction_purpose == _T.per_use:
        per_use = q6(eval_value / Decimal(n))
    elif m.transaction_purpose == _T.license:
        if m.license_type == LicenseType.ordinary:
            lic_n = lic_ordinary()
        elif m.license_type == LicenseType.exclusive:
            lic_ex = q6(eval_value / Decimal("2"))
        else:
            lic_sole = eval_value
    return PricingResult(
        share=share,
        transfer=transfer,
        per_use=per_use,
        license_ordinary=lic_n,
        license_exclusive=lic_ex,
        license_sole=lic_sole,
    )