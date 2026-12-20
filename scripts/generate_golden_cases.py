#!/usr/bin/env python3
"""生成黄金用例集 tests/golden/cases.json（AC-01 基座）。

说明：
- 本脚本内置一份「独立参考实现」（不 import valuation_engine，硬编码公式与费率表），
  用于与引擎实现互为对照，防止引擎重构造成口径漂移。
- 用例覆盖：7 类成果 × 3 种取得方式、3 种定价目的、3 种许可类型、不同基准月、
  年费分段边界（4~13 年）、规费附加项（权利要求/说明书/复审/代理费）、
  人工成本两种口径、研发周期边界、超寿命、显式允许过期参数等。
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ENGINE_VERSION = "cost-2026.1"
LEGACY_NON_INVENTION_FEE_TYPES = {"软件著作权", "自主开发的新技术", "其他"}

# --------------------------------------------------------------------------- #
# 独立参考实现（仅用于生成/校验期望值）
# --------------------------------------------------------------------------- #
R4Q = Decimal("0.0001")
R2Q = Decimal("0.01")
R6Q = Decimal("0.000001")


def D(x) -> Decimal:
    return Decimal(str(x))


def q(v: Decimal, quant: Decimal) -> Decimal:
    return v.quantize(quant, rounding=ROUND_HALF_UP)


def add_months(month: str, delta: int) -> str:
    y, m = map(int, month.split("-"))
    idx = y * 12 + (m - 1) + delta
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def mdiff(a: str, b: str) -> int:
    ya, ma = map(int, a.split("-"))
    yb, mb = map(int, b.split("-"))
    return (yb * 12 + mb) - (ya * 12 + ma)


def ref_annual_fees(patent_type: str, years: int) -> Decimal:
    if years <= 0:
        return D(0)
    if patent_type == "发明专利":
        table = [(3, 900), (6, 1200), (9, 2000), (12, 4000), (15, 6000), (20, 8000)]
    else:
        table = [(3, 600), (5, 900), (8, 1200), (10, 2000)]
    total, prev = 0, 0
    for end, rate in table:
        total += max(0, min(years, end) - prev) * rate
        prev = end
    return D(total)


def ref_patent_fee(t: str, years: int, items: int, pages: int, review: bool, agent: Decimal) -> Decimal:
    inv = t == "发明专利"
    design = t == "外观设计专利"
    secret = t == "技术秘密"
    fee = D(0)
    if not secret:
        fee += D(900 if inv else 500)
        if not design:
            if items > 10:
                fee += D(150 * (items - 10))
            if pages > 30:
                if pages > 300:
                    fee += D((pages - 300) * 100 + 270 * 50)
                else:
                    fee += D(50 * (pages - 30))
        if inv:
            fee += D(50)
        fee += D(80 * items)
        if inv:
            fee += D(2500)
        if review:
            fee += D(1000 if inv else 300)
        fee += ref_annual_fees(t, years)
    fee += agent
    return fee


def ref_calc(inp: dict, params: dict) -> dict:
    price = params["price_index"]
    lprs = params["lpr_5y"]
    nuc = params["nuclear"]
    warnings: list[str] = []

    def get(ds: dict, month: str, allow_stale: bool) -> str:
        keys = sorted(ds)
        if month in ds:
            return month
        if month > keys[-1] and allow_stale:
            warnings.append("DATA_STALE")
            return keys[-1]
        raise KeyError(f"{month} not in dataset range {keys[0]}..{keys[-1]}")

    way = inp["acquisition_way"]
    trade = inp["transaction_purpose"]
    typ = inp["achievement_type"]
    base, apply_, start, end = inp["base_date"], inp["apply_date"], inp["start_date"], inp["end_date"]
    life = inp["life_years"]
    allow_stale = bool(inp.get("allow_stale", False))

    used_months = mdiff(apply_, base)
    used_years = max(0, -(-used_months // 12))
    decay = q(D(used_years) / D(life), R2Q)
    if used_years > life:
        warnings.append("ASSET_OVER_LIFE")
        decay = D("1.00")

    base_used = get(price, base, allow_stale)
    idx_base = D(price[base_used])

    tot = D(inp.get("co_investment_total") or 0)
    self_in = D(inp.get("co_investment_self") or 0)
    share = q(self_in / tot, R6Q) if tot > 0 else D("1.000000")

    detail = {
        "used_years": used_years, "life_years": life, "decay": decay,
        "eval_value": None, "idx_base": idx_base, "base_month_used": base_used,
        "staff_cost": None, "book_cost": None, "idx_start": None, "k1": None, "rd_cost": None,
        "patent_fee_yuan": None, "idx_apply": None, "k2": None, "patent_cost": None,
        "lpr": None, "lpr_month_used": None, "period": None, "once_cost": None, "uniform_cost": None,
        "fund_cost": None, "profit": None, "replace_cost": None, "coef_name": None, "coef": None,
        "coef_month_used": None, "replace_full": None,
        "contract_month": None, "idx_contract": None, "k": None, "full": None,
    }

    if way == "委外研发":
        profit_rate = D("0.1715")
        cm = inp.get("contract_date") or start
        ic_used = get(price, cm, allow_stale)
        idx_contract = D(price[ic_used])
        k = q(idx_base / idx_contract, R4Q)
        price_ = D(inp["contract_price"])
        replace_cost = price_ * k
        full = replace_cost * (D(1) + profit_rate)
        eval_value = q(full * (D(1) - decay), R6Q)
        detail.update(
            profit_rate=profit_rate, eval_value=eval_value, contract_month=cm, idx_contract=idx_contract,
            k=k, replace_cost=q(replace_cost, R6Q), full=q(full, R6Q),
        )
    else:
        profit_rate = D("0.2101")
        computed_staff = q(D(inp["staff_count"]) * D(inp["staff_months"]) * D(inp["staff_monthly_salary"]) / D(10000), R6Q)
        st = D(inp["staff_total"])
        if st > 0:
            staff_cost = q(st, R6Q)
            if computed_staff > 0 and abs(st - computed_staff) / computed_staff > D("0.05"):
                warnings.append("STAFF_COST_MISMATCH")
        elif computed_staff > 0:
            staff_cost = computed_staff
        else:
            staff_cost = D("0.000000")
        book_cost = (D(inp["rd_expense"]) + D(inp["material_cost"]) + D(inp["travel_cost"])
                     + D(inp["depreciation"]) + D(inp["other_cost"]) + staff_cost)

        is_used = get(price, start, allow_stale)
        idx_start = D(price[is_used])
        k1 = q(idx_base / idx_start, R4Q)
        rd_cost = book_cost * k1 * k1

        fee_yuan = ref_patent_fee(typ, used_years, inp["items_count"], inp["spec_pages"], inp["has_review"], D(inp["agent_fee"]))
        ia_used = get(price, apply_, allow_stale)
        idx_apply = D(price[ia_used])
        k2 = q(idx_base / idx_apply, R4Q)
        patent_cost = fee_yuan * k2 / D(10000)

        if typ in LEGACY_NON_INVENTION_FEE_TYPES:
            warnings.append("FEE_SCHEDULE_ASSUMPTION")

        lpr_used = get(lprs, start, allow_stale)
        lpr = D(lprs[lpr_used])
        period = max(1, mdiff(start, end) // 12 + 1)
        base_cost = rd_cost + patent_cost
        if period <= 1:
            once_cost, uniform_cost = base_cost * lpr * D(period), D(0)
        else:
            once_cost, uniform_cost = D(0), base_cost * D(period) / D(2) * lpr
        fund_cost = once_cost + uniform_cost
        profit = (rd_cost + patent_cost + uniform_cost) * profit_rate
        replace_cost = rd_cost + patent_cost + fund_cost + profit

        nuc_used = get(nuc, apply_, allow_stale)
        coef_name = "license" if trade == "许可使用定价" else "convert"
        coef = D(nuc[nuc_used][coef_name])
        replace_full = replace_cost * coef
        eval_value = q(replace_full * (D(1) - decay), R6Q)

        detail.update(
            profit_rate=profit_rate, eval_value=eval_value, staff_cost=staff_cost, book_cost=q(book_cost, R6Q),
            idx_start=idx_start, k1=k1, rd_cost=q(rd_cost, R6Q), patent_fee_yuan=q(fee_yuan, R6Q),
            idx_apply=idx_apply, k2=k2, patent_cost=q(patent_cost, R6Q), lpr=lpr, lpr_month_used=lpr_used,
            period=period, once_cost=q(once_cost, R6Q), uniform_cost=q(uniform_cost, R6Q),
            fund_cost=q(fund_cost, R6Q), profit=q(profit, R6Q), replace_cost=q(replace_cost, R6Q),
            coef_name=coef_name, coef=coef, coef_month_used=nuc_used, replace_full=q(replace_full, R6Q),
        )

    # 定价
    n = inp["implementation_times"]
    lc = inp["planned_license_count"]
    pl = inp["planned_plant_count"]
    lic = inp["license_type"]

    def ord_lic():
        return q(eval_value / D(pl + 1), R6Q) if pl > 0 else q(eval_value / D(lc), R6Q)

    transfer = per_use = lic_n = lic_ex = lic_sole = None
    if way == "委外研发":
        transfer = eval_value
        per_use = q(eval_value / D(n), R6Q)
        if lic == "普通许可":
            lic_n = ord_lic()
        elif lic == "排他许可":
            lic_ex = q(eval_value / D(2), R6Q)
        else:
            lic_sole = eval_value
    else:
        if trade == "转让实施一次性定价":
            transfer = q(eval_value * share, R6Q)
        elif trade == "自行实施每次价格定价":
            per_use = q(eval_value / D(n), R6Q)
        else:
            if lic == "普通许可":
                lic_n = ord_lic()
            elif lic == "排他许可":
                lic_ex = q(eval_value / D(2), R6Q)
            else:
                lic_sole = eval_value

    if way == "共同研发" and tot == 0:
        warnings.append("JOINT_SHARE_DEFAULT")

    pricing = {"share": share, "transfer": transfer, "per_use": per_use,
               "license_ordinary": lic_n, "license_exclusive": lic_ex, "license_sole": lic_sole}
    return {"detail": detail, "pricing": pricing, "warnings": sorted(warnings),
            "requires_confirmation": any(w in ("DATA_STALE", "ASSET_OVER_LIFE") for w in warnings)}


# --------------------------------------------------------------------------- #
# 用例构造
# --------------------------------------------------------------------------- #
TYPES = ["发明专利", "实用新型专利", "外观设计专利", "技术秘密", "软件著作权", "自主开发的新技术", "其他"]
LIFE_FOR = {"发明专利": 20, "实用新型专利": 10, "外观设计专利": 15, "技术秘密": 12,
            "软件著作权": 10, "自主开发的新技术": 20, "其他": 10}

BASE_INPUT = {
    "name": "",
    "achievement_type": "发明专利",
    "acquisition_way": "自主研发",
    "transaction_purpose": "转让实施一次性定价",
    "license_type": "普通许可",
    "base_date": "2026-07", "apply_date": "2024-05", "start_date": "2023-03", "end_date": "2025-10",
    "life_years": 20, "ownership": "所有权", "completion_unit": "示例单位",
    "rd_expense": "560", "material_cost": "40", "travel_cost": "20", "depreciation": "10", "other_cost": "20",
    "staff_total": "260", "staff_count": 5, "staff_months": "20", "staff_monthly_salary": "26000",
    "contract_date": None, "contract_price": "0",
    "items_count": 0, "spec_pages": 0, "has_review": False, "agent_fee": "0",
    "implementation_times": 1, "planned_license_count": 1, "planned_plant_count": 0,
    "co_investment_total": "0", "co_investment_self": "0",
    "allow_stale": False,
}


def mk(name: str, **over) -> dict:
    d = dict(BASE_INPUT)
    d.update(over)
    d["name"] = name
    return d


def build_cases() -> list[dict]:
    cases: list[dict] = []

    def add(group: str, desc: str, inp: dict) -> None:
        cases.append({"id": f"G{len(cases) + 1:02d}", "group": group, "description": desc, "input": inp})

    # A. 自主研发 + 转让，7 类成果
    for t in TYPES:
        add("A", f"自主研发/{t}/转让实施一次性定价", mk(f"案例A-{t}", achievement_type=t, life_years=LIFE_FOR[t]))

    # B. 共同研发 + 转让（份额 300/500 = 0.6），7 类成果
    for t in TYPES:
        add("B", f"共同研发/{t}/转让（份额0.6）",
            mk(f"案例B-{t}", achievement_type=t, acquisition_way="共同研发", life_years=LIFE_FOR[t],
               co_investment_total="500", co_investment_self="300"))

    # C. 委外研发 + 转让，7 类成果，不同合同时间与价格
    c_prices = ["120", "250", "80", "300", "60", "480", "95"]
    c_dates = ["2014-06", "2015-09", "2018-03", "2020-11", "2022-05", "2024-02", "2025-08"]
    for i, t in enumerate(TYPES):
        add("C", f"委外研发/{t}/合同价格路径",
            mk(f"案例C-{t}", achievement_type=t, acquisition_way="委外研发", life_years=LIFE_FOR[t],
               contract_price=c_prices[i], contract_date=c_dates[i]))

    # D. 许可使用定价各种情形
    add("D", "自主研发/发明/普通许可-无实施家数", mk("案例D1", transaction_purpose="许可使用定价", license_type="普通许可", planned_license_count=3))
    add("D", "自主研发/发明/普通许可-已有2家实施", mk("案例D2", transaction_purpose="许可使用定价", license_type="普通许可", planned_license_count=3, planned_plant_count=2))
    add("D", "自主研发/发明/排他许可", mk("案例D3", transaction_purpose="许可使用定价", license_type="排他许可"))
    add("D", "自主研发/发明/独占许可", mk("案例D4", transaction_purpose="许可使用定价", license_type="独占许可"))
    add("D", "委外研发/发明/普通许可-已有1家实施", mk("案例D5", acquisition_way="委外研发", transaction_purpose="许可使用定价", license_type="普通许可", contract_price="200", contract_date="2022-05", planned_license_count=4, planned_plant_count=1))
    add("D", "委外研发/发明/排他许可", mk("案例D6", acquisition_way="委外研发", transaction_purpose="许可使用定价", license_type="排他许可", contract_price="200", contract_date="2022-05"))
    add("D", "委外研发/发明/独占许可", mk("案例D7", acquisition_way="委外研发", transaction_purpose="许可使用定价", license_type="独占许可", contract_price="200", contract_date="2022-05"))

    # E. 自行实施每次价格定价
    for times in (1, 3, 5, 10):
        add("E", f"自主研发/每次价格定价/实施{times}次", mk(f"案例E-{times}", transaction_purpose="自行实施每次价格定价", implementation_times=times))
    add("E", "共同研发/实用新型/每次价格定价/实施4次", mk("案例E-共同", achievement_type="实用新型专利", acquisition_way="共同研发", transaction_purpose="自行实施每次价格定价", life_years=10, implementation_times=4, co_investment_total="400", co_investment_self="150"))
    add("E", "自主研发/外观设计/每次价格定价/实施7次", mk("案例E-外观", achievement_type="外观设计专利", transaction_purpose="自行实施每次价格定价", life_years=15, implementation_times=7))

    # F. 不同基准月（覆盖 2014-2026 参数区间与 2019-08 LPR 口径切换）
    for base in ["2016-06", "2018-12", "2019-08", "2021-01", "2022-12", "2024-05", "2025-12", "2026-06"]:
        apply_ = add_months(base, -24) if add_months(base, -24) >= "2014-01" else "2014-01"
        add("F", f"自主研发/发明/基准月{base}",
            mk(f"案例F-{base}", base_date=base, apply_date=apply_, start_date="2014-01", end_date=base))

    # G. 发明专利年费分段边界（已使用年限 4~13 年）
    for k in range(4, 14):
        # k=13 时 2026-07 往前 156 个月已早于参数起点 2014-01；用 2014-01（150 个月→ceil=13 年）
        apply_ = "2014-01" if k == 13 else add_months("2026-07", -12 * k)
        start = max("2014-01", add_months(apply_, -12))
        add("G", f"发明/已使用年限={k}年（年费分段边界）",
            mk(f"案例G-{k}年", apply_date=apply_, start_date=start, end_date="2026-07"))

    # H. 规费附加项边界
    add("H", "发明/权利要求15项/说明书40页/复审/代理费5000", mk("案例H1", items_count=15, spec_pages=40, has_review=True, agent_fee="5000"))
    add("H", "发明/说明书恰好300页（无300以上加收）", mk("案例H2", items_count=0, spec_pages=300))
    add("H", "发明/说明书320页（300以上部分100元/页）", mk("案例H3", items_count=0, spec_pages=320, agent_fee="1000"))
    add("H", "发明/权利要求30项/说明书350页/复审/代理费8000", mk("案例H4", items_count=30, spec_pages=350, has_review=True, agent_fee="8000"))
    add("H", "实用新型/权利要求12项/说明书35页/复审/代理费2000", mk("案例H5", achievement_type="实用新型专利", life_years=10, items_count=12, spec_pages=35, has_review=True, agent_fee="2000"))
    add("H", "外观设计/项数15/页数100（不加收权利要求与说明书附加费）", mk("案例H6", achievement_type="外观设计专利", life_years=15, items_count=15, spec_pages=100, has_review=True, agent_fee="1500"))

    # I. 人工成本口径 / 周期边界
    add("I", "人工成本按 人数×工时×月薪 推算（staff_total=0）", mk("案例I1", staff_total="0", staff_count=6, staff_months="18", staff_monthly_salary="30000", start_date="2022-01", end_date="2026-01"))
    add("I", "人工成本合计与推算偏差>5%（触发警告）", mk("案例I2", staff_total="200", staff_count=5, staff_months="20", staff_monthly_salary="26000"))
    add("I", "研发周期 period=1（一次性投入资金成本）", mk("案例I3", start_date="2025-06", end_date="2026-02"))
    add("I", "研发周期 period=2（均匀投入资金成本）", mk("案例I4", start_date="2025-06", end_date="2026-06"))
    add("I", "研发周期恰好12个月边界（period=2）", mk("案例I5", start_date="2025-07", end_date="2026-06"))

    # J. 超过经济寿命（衰减率封顶 1，评估值为 0，high 告警）
    add("J", "实用新型/已使用11年>寿命10年（超寿命封顶）", mk("案例J1", achievement_type="实用新型专利", life_years=10, apply_date="2016-01", start_date="2014-01", end_date="2026-07"))
    add("J", "外观设计/寿命填8年/已使用11年>8年（超寿命封顶）", mk("案例J2", achievement_type="外观设计专利", life_years=8, apply_date="2016-01", start_date="2014-01", end_date="2026-07"))

    # K. 显式允许过期参数（allow_stale=True，基准 2026-12 晚于参数最新月 2026-07）
    add("K", "自主研发/基准2026-12/allow_stale（按2026-07生效指数）", mk("案例K1", base_date="2026-12", apply_date="2025-12", start_date="2024-01", end_date="2026-12", allow_stale=True))
    add("K", "委外研发/基准2026-12/allow_stale", mk("案例K2", acquisition_way="委外研发", base_date="2026-12", apply_date="2025-12", start_date="2024-01", end_date="2026-12", contract_date="2024-06", contract_price="180", allow_stale=True))

    return cases


DETAIL_INT_KEYS = {"used_years", "life_years", "period"}
DETAIL_STR_KEYS = {"base_month_used", "lpr_month_used", "coef_name", "coef_month_used", "contract_month"}


COST_STEP_KEYS = [
    "staff_cost", "book_cost", "idx_base", "idx_start", "k1", "rd_cost", "patent_fee_yuan",
    "idx_apply", "k2", "patent_cost", "lpr", "once_cost", "uniform_cost", "fund_cost",
    "profit", "replace_cost", "coef", "replace_full", "decay", "eval_value",
]
OUTSOURCED_STEP_KEYS = ["contract_price", "idx_contract", "idx_base", "k", "replace_cost", "full", "decay", "eval_value"]


def serialize_expected(inp: dict, ref: dict) -> dict:
    detail = {}
    for k, v in ref["detail"].items():
        if v is None or isinstance(v, str) or isinstance(v, int):
            detail[k] = v
        else:
            detail[k] = str(v)
    pricing = {k: (None if v is None else str(v)) for k, v in ref["pricing"].items()}

    if inp["acquisition_way"] == "委外研发":
        step_keys = OUTSOURCED_STEP_KEYS
        step_values = {**detail, "contract_price": str(q(D(inp["contract_price"]), R6Q))}
    else:
        step_keys = COST_STEP_KEYS
        step_values = detail
    steps = [{"key": k, "value": step_values[k]} for k in step_keys]

    return {
        "eval_value": str(ref["detail"]["eval_value"]),
        "detail": detail,
        "pricing": pricing,
        "steps": steps,
        "warnings": ref["warnings"],
        "requires_confirmation": ref["requires_confirmation"],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--params", default="data/clean/params_clean.json")
    ap.add_argument("--out", default="tests/golden/cases.json")
    args = ap.parse_args()

    clean = json.loads(Path(args.params).read_text(encoding="utf-8"))
    params = clean["params"]
    data_version = clean["data_version"]

    out_cases = []
    for c in build_cases():
        ref = ref_calc(c["input"], params)
        out_cases.append({"id": c["id"], "group": c["group"], "description": c["description"],
                          "input": c["input"], "expected": serialize_expected(c["input"], ref)})

    doc = {
        "schema": "golden-v1",
        "engine_version": ENGINE_VERSION,
        "data_version": data_version,
        "params_file": str(Path(args.params)),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tolerance_wan": "0.01",
        "count": len(out_cases),
        "cases": out_cases,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"generated {len(out_cases)} golden cases -> {out}")
    from collections import Counter
    print("by group:", dict(Counter(c["group"] for c in out_cases)))


if __name__ == "__main__":
    main()