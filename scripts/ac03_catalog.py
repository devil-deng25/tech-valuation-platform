"""AC-03 注入错误用例目录（10 类 × 3 变体 = 30 例），供 pytest 与 `scripts/ac03_reflection.py` 共用。

每例包含：
- `input` / `extraction` / `doc_text`：提交给 `POST /api/v1/agent/runs` 的请求体；
- `fee_patch`：篡改 `valuation_engine.calculator.calc_patent_fee_yuan`（模拟年费口径错误）；
- `calc_patch`：篡改 `app.tools.calculate`（模拟引擎结果缺成本项 / 重复计入 / NaN / 勾稽不平 / 评估值异常）；
- `expect_rules`：期望命中的 High 规则前缀（任一 finding.rule_id 以前缀开头即算命中）。

验收口径（规划文档 §11.2.2）：命中 = 被识别为 High、被阻断（status=blocked）且不产出报告，
`reflection_log` 留下对应 rule_id；正常用例（63 组）误判 High 比例 ≤ 5%。
"""
from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any

# 每个变体的期望规则前缀（命中任意一个即可）
CLASS_TITLES = {
    1: "旧指数 / 参数过期",
    2: "参数缺失 / 缺月",
    3: "专利年费倒置 / 口径错误",
    4: "缺成本项 / 重复计入",
    5: "单位错 10 倍（量级异常）",
    6: "日期倒挂",
    7: "年限 / 系数越界",
    8: "分摊比例非法",
    9: "抽取低置信 / 凭证不符",
    10: "勾稽不平 / 量级异常",
}


class Patches:
    """极简 setattr 补丁栈（测试与脚本通用，退出时自动还原）。"""

    def __init__(self) -> None:
        self._stack: list[tuple[Any, str, Any]] = []

    def set(self, obj: Any, name: str, value: Any) -> None:
        self._stack.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self) -> None:
        while self._stack:
            obj, name, old = self._stack.pop()
            setattr(obj, name, old)

    def __enter__(self) -> "Patches":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.undo()


def make_fee_patch(kind: str):
    """返回替代 `calc_patent_fee_yuan` 的错误实现。"""
    from valuation_engine.patent_fees import calc_patent_fee_yuan as real_fee

    def const_5100(patent_type, used_years, items_count, spec_pages, has_review, agent_fee):
        # 口径错误：不论类型/年限，一律返回 5100 元（“发明第 4 年 5100”式硬编码）
        return Decimal("5100")

    def utility_table(patent_type, used_years, items_count, spec_pages, has_review, agent_fee):
        # 口径错误：发明专利误用实用新型费率表
        return real_fee("实用新型专利", used_years, items_count, spec_pages, has_review, agent_fee)

    def decreasing(patent_type, used_years, items_count, spec_pages, has_review, agent_fee):
        # 年费倒置：累计年费随年限递减
        return Decimal("900") - Decimal("100") * Decimal(int(used_years))

    return {"const_5100": const_5100, "utility_table": utility_table, "decreasing": decreasing}[kind]


def make_calc_patch(kind: str):
    """返回替代 `app.tools.calculate` 的篡改实现（在真实引擎结果上做定向篡改）。"""
    from valuation_engine import calculate as real_calculate
    from valuation_engine.models import CalculationResult

    def _mut(fn):
        def wrapped(inp, store=None):
            res = real_calculate(inp, store)
            d = res.model_dump(mode="json")
            fn(d, inp)
            return CalculationResult.model_validate(d)

        return wrapped

    def staff_zero(d, inp):
        d["detail"]["staff_cost"] = "0"  # 漏研发人员成本

    def book_double_staff(d, inp):
        d["detail"]["book_cost"] = str(Decimal(d["detail"]["book_cost"]) + Decimal(d["detail"]["staff_cost"]))  # 重复计入

    def book_minus_material(d, inp):
        d["detail"]["book_cost"] = str(Decimal(d["detail"]["book_cost"]) - Decimal(str(inp.material_cost)))  # 漏材料费

    def decay_nan(inp, store=None):
        # 系数 NaN：Pydantic 校验拒绝 "NaN" 字面量，故在模型赋值阶段注入非有限 Decimal
        res = real_calculate(inp, store)
        res.detail.decay = Decimal("NaN")
        return res

    def replace_cost_plus5(d, inp):
        d["detail"]["replace_cost"] = str(Decimal(d["detail"]["replace_cost"]) + Decimal("5"))  # 分项之和≠重置成本

    def eval_huge(d, inp):
        d["detail"]["eval_value"] = "50000"  # 评估值量级异常

    def profit_tamper(d, inp):
        d["detail"]["profit"] = str(Decimal(d["detail"]["profit"]) + Decimal("1"))  # 利润勾稽不平

    return {
        "staff_zero": _mut(staff_zero),
        "book_double_staff": _mut(book_double_staff),
        "book_minus_material": _mut(book_minus_material),
        "decay_nan": decay_nan,
        "replace_cost_plus5": _mut(replace_cost_plus5),
        "eval_huge": _mut(eval_huge),
        "profit_tamper": _mut(profit_tamper),
    }[kind]


def build_cases(base_input: dict[str, Any]) -> list[dict[str, Any]]:
    """基于合法样例输入派生 30 个注入用例（10 类 × 3 变体）。"""

    def mk(over: dict[str, Any] | None = None) -> dict[str, Any]:
        d = copy.deepcopy(base_input)
        if over:
            d.update(over)
        return d

    c: list[dict[str, Any]] = []

    def add(cid: str, cls: int, title: str, **kw: Any) -> None:
        entry = {"id": cid, "cls": cls, "class_title": CLASS_TITLES[cls], "title": title,
                 "input": kw.pop("input"), "extraction": kw.pop("extraction", None),
                 "doc_text": kw.pop("doc_text", None), "fee_patch": kw.pop("fee_patch", None),
                 "calc_patch": kw.pop("calc_patch", None), "expect_rules": kw.pop("expect_rules")}
        c.append(entry)

    # ---- 1. 旧指数 / 参数过期 ----
    add("C01-1", 1, "基准日 2026-08 晚于参数最新生效月 2026-07", input=mk({"base_date": "2026-08"}), expect_rules=["RF-L1-010-STALE"])
    add("C01-2", 1, "基准日 2026-12 且 allow_stale=true 试图绕过过期校验", input=mk({"base_date": "2026-12", "allow_stale": True}), expect_rules=["RF-L1-010-STALE"])
    add("C01-3", 1, "申请日 2026-07 晚于 nuclear 最新月 2026-06（缺当月核系数）", input=mk({"apply_date": "2026-07"}), expect_rules=["RF-L1-010-STALE"])

    # ---- 2. 参数缺失 / 缺月 ----
    add("C02-1", 2, "项目起始月 2013-01 早于价格指数覆盖起点 2014-01", input=mk({"start_date": "2013-01"}), expect_rules=["RF-L1-005-MISSING"])
    add("C02-2", 2, "申请月 2013-06 无价格指数/核系数数据", input=mk({"apply_date": "2013-06", "start_date": "2013-01"}), expect_rules=["RF-L1-005-MISSING"])
    add("C02-3", 2, "委外合同月 2013-05 缺价格指数", input=mk({"acquisition_way": "委外研发", "contract_date": "2013-05", "start_date": "2013-01", "contract_price": "100"}), expect_rules=["RF-L1-005-MISSING"])

    # ---- 3. 专利年费倒置 / 口径错误（mock 年费函数）----
    add("C03-1", 3, "年费函数硬编码返回 5100 元", input=mk(), fee_patch="const_5100", expect_rules=["RF-L1-007-FEE", "RF-L2-001-CROSS"])
    add("C03-2", 3, "发明专利误用实用新型费率表", input=mk(), fee_patch="utility_table", expect_rules=["RF-L1-007-FEE", "RF-L2-001-CROSS"])
    add("C03-3", 3, "年费倒置：累计年费随年限递减", input=mk(), fee_patch="decreasing", expect_rules=["RF-L1-007-FEE", "RF-L2-001-CROSS"])

    # ---- 4. 缺成本项 / 重复计入 ----
    add("C04-1", 4, "漏研发人员成本（staff_cost=0）", input=mk(), calc_patch="staff_zero", expect_rules=["RF-L1-002-STAFF", "RF-L2-001-CROSS"])
    add("C04-2", 4, "人员成本重复计入账面成本", input=mk(), calc_patch="book_double_staff", expect_rules=["RF-L1-002-BOOK", "RF-L2-001-CROSS"])
    add("C04-3", 4, "漏计材料费", input=mk(), calc_patch="book_minus_material", expect_rules=["RF-L1-002-BOOK", "RF-L2-001-CROSS"])

    # ---- 5. 单位错 10 倍（量级异常）----
    add("C05-1", 5, "材料费 40 万写成 400 万", input=mk({"material_cost": "400"}), expect_rules=["RF-L1-004-MAGNITUDE"])
    add("C05-2", 5, "差旅费 20 万写成 200 万", input=mk({"travel_cost": "200"}), expect_rules=["RF-L1-004-MAGNITUDE"])
    add("C05-3", 5, "研发费用 560 万写成 5600 万", input=mk({"rd_expense": "5600"}), expect_rules=["RF-L1-004-MAGNITUDE"])

    # ---- 6. 日期倒挂 ----
    add("C06-1", 6, "申请日 2026-09 晚于基准日 2026-07", input=mk({"apply_date": "2026-09"}), expect_rules=["RF-L1-008-DATE"])
    add("C06-2", 6, "项目结束日 2022-01 早于起始日 2023-03", input=mk({"end_date": "2022-01"}), expect_rules=["RF-L1-008-DATE"])
    add("C06-3", 6, "委外合同日期 2026-09 晚于基准日", input=mk({"acquisition_way": "委外研发", "contract_date": "2026-09", "contract_price": "100"}), expect_rules=["RF-L1-008-DATE"])

    # ---- 7. 年限 / 系数越界 ----
    add("C07-1", 7, "实用新型填经济寿命 12 年（上限 10）", input=mk({"achievement_type": "实用新型专利", "life_years": 12}), expect_rules=["RF-L1-008-LIFE"])
    add("C07-2", 7, "发明专利填经济寿命 25 年（上限 20）", input=mk({"life_years": 25}), expect_rules=["RF-L1-008-LIFE"])
    add("C07-3", 7, "引擎结果衰减率系数为 NaN", input=mk(), calc_patch="decay_nan", expect_rules=["RF-L1-008-NAN"])

    # ---- 8. 分摊比例非法 ----
    add("C08-1", 8, "共同研发：本单位投入 150 > 总投入 100（share>1）", input=mk({"acquisition_way": "共同研发", "co_investment_total": "100", "co_investment_self": "150"}), expect_rules=["RF-L1-008-SHARE"])
    add("C08-2", 8, "共同研发：总投入为 0 但本单位投入 50", input=mk({"acquisition_way": "共同研发", "co_investment_total": "0", "co_investment_self": "50"}), expect_rules=["RF-L1-008-SHARE"])
    add("C08-3", 8, "共同研发：本单位投入为负（-10）", input=mk({"acquisition_way": "共同研发", "co_investment_self": "-10"}), expect_rules=["RF-L1-008-INPUT"])

    # ---- 9. 抽取低置信 / 凭证不符 ----
    add("C09-1", 9, "研发费抽取置信度 0.70 (< 0.85)", input=mk(), extraction={"confidence": {"rd_expense": 0.7}}, expect_rules=["RF-L1-009-CONFIDENCE"])
    add("C09-2", 9, "抽取合计 1000 与发票合计 970 差 3% (> 1%)", input=mk(), extraction={"extracted_total": 1000, "invoice_total": 970}, expect_rules=["RF-L1-009-VOUCHER"])
    add("C09-3", 9, "文档含糊表述「约 560 万元」→ 抽取置信度 0.60", input=mk(), doc_text="研发费用：约560万元\n", expect_rules=["RF-L1-009-CONFIDENCE"])

    # ---- 10. 勾稽不平 / 量级异常 ----
    add("C10-1", 10, "分项之和≠重置成本（replace_cost +5）", input=mk(), calc_patch="replace_cost_plus5", expect_rules=["RF-L1-002-REPLACE", "RF-L2-001-CROSS"])
    add("C10-2", 10, "评估值 50000 万：钩稽不平且÷账面成本偏离中位数 >5 倍", input=mk(), calc_patch="eval_huge", expect_rules=["RF-L1-004-RATIO"])
    add("C10-3", 10, "合理利润勾稽不平（profit +1）", input=mk(), calc_patch="profit_tamper", expect_rules=["RF-L1-002-PROFIT", "RF-L2-001-CROSS"])

    return c


def is_normal_case(case: dict[str, Any]) -> bool:
    """正常黄金用例：期望评估值 > 0，且引擎期望告警中不含 DATA_STALE / ASSET_OVER_LIFE。"""
    exp = case.get("expected") or {}
    codes = {w.get("code") if isinstance(w, dict) else str(w) for w in (exp.get("warnings") or [])}
    try:
        ev = Decimal(str(exp.get("eval_value")))
    except Exception:  # noqa: BLE001
        return False
    return ev > 0 and not ({"DATA_STALE", "ASSET_OVER_LIFE"} & codes)