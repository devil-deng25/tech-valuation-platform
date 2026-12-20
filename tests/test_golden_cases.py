"""AC-01 黄金用例回归：67 组用例的评估值、定价、全部中间步骤必须 100% 对齐。

金额误差 ≤ 0.01 万元；系数/指数/利率按更严容差；任意一条失败即不通过。
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from valuation_engine import ENGINE_VERSION, calculate, get_default_store

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_PATH = ROOT / "tests" / "golden" / "cases.json"
GOLDEN = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
CASES = GOLDEN["cases"]
MONEY_TOL = Decimal(str(GOLDEN.get("tolerance_wan", "0.01")))

# 非金额字段的严格容差（金额/万元默认 MONEY_TOL）
STRICT_TOL = {
    "k": Decimal("0.0001"),
    "k1": Decimal("0.0001"),
    "k2": Decimal("0.0001"),
    "decay": Decimal("0.001"),
    "coef": Decimal("0.000001"),
    "profit_rate": Decimal("0.000001"),
    "lpr": Decimal("0.000001"),
    "idx_base": Decimal("0.000001"),
    "idx_start": Decimal("0.000001"),
    "idx_apply": Decimal("0.000001"),
    "idx_contract": Decimal("0.000001"),
}
EXACT_INT_KEYS = {"used_years", "life_years", "period"}
EXACT_STR_KEYS = {"base_month_used", "lpr_month_used", "coef_name", "coef_month_used", "contract_month"}


def _tol_for(key: str) -> Decimal:
    return STRICT_TOL.get(key, MONEY_TOL)


def test_golden_metadata():
    assert GOLDEN["schema"] == "golden-v1"
    assert GOLDEN["engine_version"] == ENGINE_VERSION
    assert GOLDEN["count"] == len(CASES)
    assert GOLDEN["count"] >= 30, "AC-01 要求黄金用例不少于 30 组"
    assert GOLDEN["data_version"] == get_default_store().data_version
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)), "用例 ID 不能重复"


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_golden_case(case: dict):
    result = calculate(case["input"])
    exp = case["expected"]
    cid = case["id"]

    assert result.ok is True
    assert result.engine_version == GOLDEN["engine_version"]
    assert result.data_version == GOLDEN["data_version"]

    # 1) 评估值
    exp_eval = Decimal(str(exp["eval_value"]))
    assert abs(result.detail.eval_value - exp_eval) <= MONEY_TOL, (
        f"{cid} 评估值不一致: {result.detail.eval_value} vs {exp_eval}"
    )

    # 2) 全部中间量
    actual_detail = result.detail.model_dump()
    assert set(actual_detail.keys()) == set(exp["detail"].keys()), f"{cid} 中间量字段集合不一致"
    for key, ev in exp["detail"].items():
        av = actual_detail[key]
        if ev is None:
            assert av is None, f"{cid} {key}: 期望 None，实际 {av}"
        elif key in EXACT_INT_KEYS:
            assert isinstance(av, int) and av == ev, f"{cid} {key}: {av} != {ev}"
        elif key in EXACT_STR_KEYS:
            assert av == ev, f"{cid} {key}: {av} != {ev}"
        else:
            assert av is not None, f"{cid} {key}: 期望 {ev}，实际 None"
            diff = abs(Decimal(av) - Decimal(str(ev)))
            assert diff <= _tol_for(key), f"{cid} {key}: {av} vs {ev} (diff={diff}, tol={_tol_for(key)})"

    # 3) 定价
    pricing = result.pricing.model_dump()
    for key, ev in exp["pricing"].items():
        av = pricing[key]
        if ev is None:
            assert av is None, f"{cid} pricing.{key}: 期望 None，实际 {av}"
        else:
            assert av is not None, f"{cid} pricing.{key}: 期望 {ev}，实际 None"
            diff = abs(Decimal(av) - Decimal(str(ev)))
            assert diff <= MONEY_TOL, f"{cid} pricing.{key}: {av} vs {ev}"

    # 4) 步骤顺序与数值
    exp_steps = exp["steps"]
    assert [s["key"] for s in exp_steps] == [s.key for s in result.steps], f"{cid} steps 顺序不一致"
    for es, actual in zip(exp_steps, result.steps):
        ev = Decimal(str(es["value"]))
        diff = abs(actual.value - ev)
        assert diff <= _tol_for(es["key"]), f"{cid} step {es['key']}: {actual.value} vs {ev}"

    # 5) 告警与确认标记
    assert sorted(w.code for w in result.warnings) == sorted(exp["warnings"]), (
        f"{cid} warnings: {[w.code for w in result.warnings]} vs {exp['warnings']}"
    )
    assert result.requires_confirmation == exp["requires_confirmation"]