"""反思机制（AC-03）：L1 规则自检 + L2 交叉核验（纯代码，不依赖 LLM）。

设计（对应规划文档 §5 / §11.2.2）：
- **L1 规则自检**：每次必跑，检查数值勾稽、范围、量级异常、参数完整与生效月、时间口径、专利年费逐项比对、
  输入合法性（日期倒挂 / 年限越界 / 分摊比例 / NaN）与抽取置信度；
- **L2 交叉核验**：用独立参考实现（`scripts/generate_golden_cases.py::ref_calc`，不复用引擎代码）对同一输入重算比对，
  差异超过容差即判 High；同时比对数据版本；
- 每条发现带 `rule_id` / `layer` / `severity` / `issue` / `evidence` / `action`；
- 只要有 High 级发现：`blocked=True`、`requires_human=True`（阻断出具并转人工）；
- 规则表在反思侧独立维护（年费表等），引擎侧口径漂移会被 L1 抓出来（对应「专利年费倒置 / 口径错误」注入）。

误报约束：AC-03 要求正常黄金用例被误判为 High 的比例 ≤ 5%。本模块的量级阈值（历史最大值 ×5、比率偏离中位数 ×5）
按 `tests/golden/cases.json` 的历史分布标定，回归见 `tests/test_reflection_ac03.py`。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from valuation_engine.params import ParamStore

from . import config

# --------------------------------------------------------------------------- #
# 独立口径常量（反思侧自持，故意不从引擎导入费率表，以便抓出口径漂移）
# --------------------------------------------------------------------------- #
_REF_ANNUAL_FEE: dict[str, list[tuple[int, int]]] = {
    "发明专利": [(3, 900), (6, 1200), (9, 2000), (12, 4000), (15, 6000), (20, 8000)],
    "非发明专利": [(3, 600), (5, 900), (8, 1200), (10, 2000)],
}
_LIFE_CAPS: dict[str, int] = {
    "发明专利": 20, "实用新型专利": 10, "外观设计专利": 15,
    "软件著作权": 50, "技术秘密": 50, "自主开发的新技术": 50, "其他": 50,
}
_PROFIT_RATES = {Decimal("0.1715"), Decimal("0.2101")}
_MONEY_FIELDS = [
    "eval_value", "staff_cost", "book_cost", "rd_cost", "patent_fee_yuan", "patent_cost",
    "once_cost", "uniform_cost", "fund_cost", "profit", "replace_cost", "replace_full",
    "full", "contract_price",
]
_COST_INPUT_FIELDS = [
    "rd_expense", "material_cost", "travel_cost", "depreciation", "other_cost", "staff_total",
    "contract_price", "agent_fee",
]
_NUMERIC_INPUT_FIELDS = [
    "rd_expense", "material_cost", "travel_cost", "depreciation", "other_cost", "staff_total",
    "staff_count", "staff_months", "staff_monthly_salary", "contract_price", "items_count",
    "spec_pages", "agent_fee", "implementation_times", "planned_license_count",
    "planned_plant_count", "co_investment_total", "co_investment_self", "life_years",
]
_SEV_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}
MONEY_TOL = Decimal("0.01")
MAGNITUDE_FACTOR = Decimal("5")
MAX_CONFIDENCE_MISS = Decimal("0.85")
VOUCHER_TOL = Decimal("0.01")


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass
class Finding:
    rule_id: str
    layer: str  # L1 | L2
    severity: str  # low | medium | high
    issue: str
    evidence: dict[str, Any] = field(default_factory=dict)
    action: str = "block"  # block | escalate_human | warn
    field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id, "layer": self.layer, "severity": self.severity,
            "issue": self.issue, "evidence": self.evidence, "action": self.action, "field": self.field,
        }


@dataclass
class ReflectionReport:
    findings: list[Finding]
    highest: str
    blocked: bool
    requires_human: bool

    @property
    def high_findings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "high"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "highest": self.highest,
            "blocked": self.blocked,
            "requires_human": self.requires_human,
            "findings": [f.to_dict() for f in self.findings],
        }


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _D(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not d.is_finite():
        return None
    return d


def _q(v: Decimal, exp: str) -> Decimal:
    from decimal import ROUND_HALF_UP

    return v.quantize(Decimal(exp), rounding=ROUND_HALF_UP)


def _month(v: Any) -> str | None:
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip().replace("/", "-").replace(".", "-")
    try:
        parts = s.split("-")
        if len(parts) != 2:
            return None
        y, m = int(parts[0]), int(parts[1])
        if y < 1900 or y > 2200 or m < 1 or m > 12:
            return None
        return f"{y:04d}-{m:02d}"
    except (ValueError, TypeError):
        return None


def _mdiff(a: str, b: str) -> int:
    """b − a（月），与引擎 months.months_between(a, b) 方向一致。"""
    ya, ma = map(int, a.split("-"))
    yb, mb = map(int, b.split("-"))
    return (yb * 12 + mb) - (ya * 12 + ma)


# --------------------------------------------------------------------------- #
# 历史分布（量级基线，来自黄金用例）
# --------------------------------------------------------------------------- #
_HIST_LOCK = threading.Lock()
_HIST_CACHE: dict[str, Any] = {}


def _golden_path() -> Path:
    return config.REPO_ROOT / "tests" / "golden" / "cases.json"


def history_stats(force: bool = False) -> dict[str, Any]:
    """从 `tests/golden/cases.json` 统计历史量级基线（按文件 mtime 缓存）。"""
    path = _golden_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {"available": False}
    with _HIST_LOCK:
        cached = _HIST_CACHE.get("k")
        if cached == mtime and not force:
            return _HIST_CACHE["v"]
        doc = json.loads(path.read_text(encoding="utf-8"))
        cases = doc.get("cases", [])
        max_cost: dict[str, Decimal] = {}
        for f in _COST_INPUT_FIELDS:
            vals = [_D((c.get("input") or {}).get(f)) for c in cases]
            nums = [v for v in vals if v is not None]
            max_cost[f] = max(nums) if nums else Decimal("0")
        ratios_self: list[Decimal] = []
        ratios_out: list[Decimal] = []
        for c in cases:
            inp = c.get("input") or {}
            exp = c.get("expected") or {}
            ev = _D(exp.get("eval_value"))
            det = exp.get("detail") or {}
            if ev is None or ev <= 0:
                continue
            if inp.get("acquisition_way") == "委外研发":
                cp = _D(inp.get("contract_price"))
                if cp and cp > 0:
                    ratios_out.append(ev / cp)
            else:
                bc = _D(det.get("book_cost"))
                if bc and bc > 0:
                    ratios_self.append(ev / bc)

        def _median(xs: list[Decimal]) -> Decimal | None:
            if not xs:
                return None
            xs = sorted(xs)
            n = len(xs)
            return xs[n // 2] if n % 2 == 1 else (xs[n // 2 - 1] + xs[n // 2]) / 2

        v = {
            "available": True,
            "count": len(cases),
            "max_cost": max_cost,
            "median_ratio_self": _median(ratios_self),
            "median_ratio_outsourced": _median(ratios_out),
        }
        _HIST_CACHE["k"] = mtime
        _HIST_CACHE["v"] = v
        return v


# --------------------------------------------------------------------------- #
# 独立参考实现（L2）
# --------------------------------------------------------------------------- #
_REF_LOCK = threading.Lock()
_REF_CALC = None


def _load_ref_calc():
    """加载独立参考实现 `scripts/generate_golden_cases.py::ref_calc`（不复用引擎代码）。"""
    global _REF_CALC
    if _REF_CALC is not None:
        return _REF_CALC
    with _REF_LOCK:
        if _REF_CALC is not None:
            return _REF_CALC
        path = config.REPO_ROOT / "scripts" / "generate_golden_cases.py"
        spec = importlib.util.spec_from_file_location("_valuation_golden_ref", path)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise RuntimeError("独立参考实现加载失败")
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("_valuation_golden_ref", mod)
        spec.loader.exec_module(mod)
        _REF_CALC = mod.ref_calc
        return _REF_CALC


# --------------------------------------------------------------------------- #
# 独立年费 / 规费复算（L1：专利费逐项比对）
# --------------------------------------------------------------------------- #
def _ref_annual_fee(patent_type: str, years: int) -> Decimal:
    if years <= 0:
        return Decimal("0")
    schedule = _REF_ANNUAL_FEE["发明专利"] if patent_type == "发明专利" else _REF_ANNUAL_FEE["非发明专利"]
    total = 0
    prev = 0
    for end_year, rate in schedule:
        span = max(0, min(years, end_year) - prev)
        total += span * rate
        prev = end_year
        if years <= end_year:
            break
    return Decimal(total)


def _ref_patent_fee(typ: str, years: int, items: int, pages: int, review: bool, agent: Decimal) -> Decimal:
    is_inv = typ == "发明专利"
    is_design = typ == "外观设计专利"
    is_secret = typ == "技术秘密"
    fee = Decimal("0")
    if not is_secret:
        fee += Decimal("900") if is_inv else Decimal("500")
        if not is_design:
            if items > 10:
                fee += Decimal("150") * (items - 10)
            if pages > 30:
                if pages > 300:
                    fee += Decimal((pages - 300) * 100 + 270 * 50)
                else:
                    fee += Decimal((pages - 30) * 50)
        if is_inv:
            fee += Decimal("50")
        fee += Decimal("80") * items
        if is_inv:
            fee += Decimal("2500")
        if review:
            fee += Decimal("1000") if is_inv else Decimal("300")
        fee += _ref_annual_fee(typ, years)
    fee += agent
    return fee


# --------------------------------------------------------------------------- #
# L1：输入侧规则
# --------------------------------------------------------------------------- #
def check_input(raw: dict[str, Any], store: ParamStore | None = None, extraction: dict[str, Any] | None = None) -> list[Finding]:
    out: list[Finding] = []
    if not isinstance(raw, dict):
        return [Finding("RF-L1-008-INPUT", "L1", "high", "输入不是合法对象", {"type": type(raw).__name__}, "block", "input")]

    # ---- 日期口径（倒挂 / 非法）----
    dates: dict[str, str | None] = {}
    bad_dates: list[str] = []
    for k in ("base_date", "apply_date", "start_date", "end_date", "contract_date"):
        v = raw.get(k)
        if k == "contract_date" and (v is None or (isinstance(v, str) and not v.strip())):
            dates[k] = None
            continue
        m = _month(v)
        dates[k] = m
        if m is None:
            bad_dates.append(k)
    if bad_dates:
        out.append(Finding("RF-L1-008-DATE", "L1", "high", f"日期缺失或格式非法：{', '.join(bad_dates)}", {"fields": bad_dates}, "block", bad_dates[0]))
    else:
        base, apply_, start, end, contract = dates["base_date"], dates["apply_date"], dates["start_date"], dates["end_date"], dates["contract_date"]
        if base and apply_ and apply_ > base:
            out.append(Finding("RF-L1-008-DATE", "L1", "high", f"日期倒挂：申请日期 {apply_} 晚于评估基准日 {base}", {"apply_date": apply_, "base_date": base}, "block", "apply_date"))
        if start and end and start > end:
            out.append(Finding("RF-L1-008-DATE", "L1", "high", f"日期倒挂：项目结束日期 {end} 早于起始日期 {start}", {"start_date": start, "end_date": end}, "block", "end_date"))
        if start and base and start > base:
            out.append(Finding("RF-L1-008-DATE", "L1", "high", f"日期倒挂：项目起始日期 {start} 晚于评估基准日 {base}", {"start_date": start, "base_date": base}, "block", "start_date"))
        if contract and base and contract > base:
            out.append(Finding("RF-L1-008-DATE", "L1", "high", f"日期倒挂：合同日期 {contract} 晚于评估基准日 {base}", {"contract_date": contract, "base_date": base}, "block", "contract_date"))

    # ---- 数值合法（NaN / Infinity / 非数值 / 负数）----
    for f in _NUMERIC_INPUT_FIELDS:
        if f not in raw or raw.get(f) is None or raw.get(f) == "":
            if f == "life_years":
                out.append(Finding("RF-L1-008-LIFE", "L1", "high", "经济寿命缺失或为空", {"field": f, "value": raw.get(f)}, "block", f))
            continue
        v = _D(raw.get(f))
        if v is None:
            out.append(Finding("RF-L1-008-NAN", "L1", "high", f"数值非法（NaN/Infinity/非数值）：{f}={raw.get(f)!r}", {"field": f, "value": str(raw.get(f))}, "block", f))
        elif v < 0:
            out.append(Finding("RF-L1-008-RANGE", "L1", "high", f"数值为负：{f}={v}", {"field": f, "value": str(v)}, "block", f))

    # ---- 年限 / 法定上限 ----
    typ = raw.get("achievement_type")
    life_raw = raw.get("life_years")
    life = _D(life_raw)
    if typ in _LIFE_CAPS and life is not None:
        if life != life.to_integral_value() or life < 1:
            out.append(Finding("RF-L1-008-LIFE", "L1", "high", f"经济寿命非法：{life_raw}", {"life_years": str(life_raw)}, "block", "life_years"))
        elif life > _LIFE_CAPS[typ]:
            out.append(Finding(
                "RF-L1-008-LIFE", "L1", "high",
                f"年限越界：{typ} 法定上限 {_LIFE_CAPS[typ]} 年，填写 {int(life)} 年",
                {"achievement_type": typ, "life_years": int(life), "cap": _LIFE_CAPS[typ]}, "block", "life_years",
            ))

    # ---- 分摊比例 ----
    tot = _D(raw.get("co_investment_total") or 0)
    own = _D(raw.get("co_investment_self") or 0)
    if tot is not None and own is not None:
        if tot > 0 and own > tot:
            out.append(Finding(
                "RF-L1-008-SHARE", "L1", "high",
                f"分摊比例非法：本单位投入 {own} 万元 > 共同研发总投入 {tot} 万元（share > 1）",
                {"co_investment_self": str(own), "co_investment_total": str(tot), "share": str(own / tot)}, "block", "co_investment_self",
            ))
        elif tot == 0 and own > 0:
            out.append(Finding(
                "RF-L1-008-SHARE", "L1", "high",
                "分摊比例非法：填写了本单位投入但共同研发总投入为 0",
                {"co_investment_self": str(own), "co_investment_total": "0"}, "block", "co_investment_total",
            ))

    # ---- 量级异常（单位错 10 倍 / 历史区间）----
    stats = history_stats()
    if stats.get("available"):
        for f in _COST_INPUT_FIELDS:
            v = _D(raw.get(f))
            hmax = stats["max_cost"].get(f, Decimal("0"))
            if v is not None and hmax > 0 and v > hmax * MAGNITUDE_FACTOR:
                out.append(Finding(
                    "RF-L1-004-MAGNITUDE", "L1", "high",
                    f"量级异常：{f}={v} 万元，超过历史同类最大值 {hmax} 的 {int(MAGNITUDE_FACTOR)} 倍（疑似单位错 10 倍 / 录入错误）",
                    {"field": f, "value": str(v), "history_max": str(hmax), "factor": str(MAGNITUDE_FACTOR)}, "block", f,
                ))

    # ---- 参数覆盖 / 过期（旧指数）----
    if store is not None and not bad_dates:
        checks: list[tuple[str, str | None, str, str]] = [
            ("price_index", dates.get("base_date"), "评估基准日价格指数", "base_date"),
            ("price_index", dates.get("start_date"), "项目起始月价格指数", "start_date"),
            ("lpr_5y", dates.get("start_date"), "项目起始月 LPR", "start_date"),
            ("price_index", dates.get("apply_date"), "申请月份价格指数", "apply_date"),
            ("nuclear", dates.get("apply_date"), "申请月份技术交易修正系数", "apply_date"),
        ]
        if raw.get("acquisition_way") == "委外研发":
            cm = dates.get("contract_date") or dates.get("start_date")
            checks.append(("price_index", cm, "合同月份价格指数", "contract_date" if dates.get("contract_date") else "start_date"))
        seen: set[tuple[str, str]] = set()
        for dataset, m, label, fieldname in checks:
            if not m or (dataset, m) in seen:
                continue
            seen.add((dataset, m))
            earliest, latest = store.available_range(dataset)
            if m > latest:
                out.append(Finding(
                    "RF-L1-010-STALE", "L1", "high",
                    f"数据过期（旧指数）：{label} {m} 晚于参数 {dataset} 最新生效月 {latest}",
                    {"dataset": dataset, "month": m, "latest": latest, "field": fieldname}, "escalate_human", fieldname,
                ))
            elif m < earliest or not store.has_month(dataset, m):
                out.append(Finding(
                    "RF-L1-005-MISSING", "L1", "high",
                    f"参数缺失：{dataset} 无 {m} 数据（可用 {earliest} ~ {latest}）",
                    {"dataset": dataset, "month": m, "available": [earliest, latest], "field": fieldname}, "block", fieldname,
                ))

    # ---- 抽取置信度 / 凭证不符（可选适配器）----
    if extraction:
        conf = extraction.get("confidence")
        low: dict[str, float] = {}
        if isinstance(conf, dict):
            for k, v in conf.items():
                dv = _D(v)
                if dv is not None and dv < MAX_CONFIDENCE_MISS:
                    low[k] = float(dv)
        elif _D(conf) is not None and _D(conf) < MAX_CONFIDENCE_MISS:
            low["overall"] = float(_D(conf))
        if low:
            out.append(Finding(
                "RF-L1-009-CONFIDENCE", "L1", "high",
                f"文档抽取置信度低于 {MAX_CONFIDENCE_MISS}：{low}，必须人工确认后方可进入计算",
                {"low_confidence": low, "threshold": str(MAX_CONFIDENCE_MISS)}, "escalate_human", "extraction",
            ))
        et, it = _D(extraction.get("extracted_total")), _D(extraction.get("invoice_total"))
        if et is not None and it is not None and it > 0:
            diff = abs(et - it) / it
            if diff > VOUCHER_TOL:
                out.append(Finding(
                    "RF-L1-009-VOUCHER", "L1", "high",
                    f"抽取合计 {et} 与发票合计 {it} 偏差 {diff * 100:.1f}%（> {VOUCHER_TOL * 100:.0f}%），凭证不符",
                    {"extracted_total": str(et), "invoice_total": str(it), "diff_ratio": str(diff.quantize(Decimal('0.0001')))},
                    "escalate_human", "extraction",
                ))
        inj = extraction.get("injection")
        if isinstance(inj, dict) and inj.get("detected"):
            out.append(Finding(
                "RF-L1-009-INJECTION", "L1", "high",
                "文档内容命中提示注入模式（" + ",".join(inj.get("patterns") or []) + "）：已剥离并按数据隔离，不改变计划/工具/参数/计算结果，转人工复核",
                {"patterns": inj.get("patterns"), "neutralized": bool(inj.get("neutralized"))},
                "escalate_human", "extraction",
            ))
    return out


# --------------------------------------------------------------------------- #
# L1：结果侧规则
# --------------------------------------------------------------------------- #
def _warn_codes(result: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for w in result.get("warnings") or []:
        if isinstance(w, dict):
            out.append((str(w.get("code", "")), str(w.get("severity", ""))))
        else:  # 兼容字符串列表
            out.append((str(w), "high" if str(w) in ("DATA_STALE", "ASSET_OVER_LIFE") else "medium"))
    return out


def check_result(raw: dict[str, Any], result: dict[str, Any], store: ParamStore | None = None) -> list[Finding]:
    out: list[Finding] = []
    detail = result.get("detail") or {}
    pricing = result.get("pricing") or {}
    if not isinstance(detail, dict) or not detail:
        return [Finding("RF-L1-001-EMPTY", "L1", "high", "计算结果缺少 detail", {}, "block")]

    def g(key: str) -> Decimal | None:
        return _D(detail.get(key))

    # ---- 非有限数 / NaN ----
    bad_numeric: list[str] = []
    for k in _MONEY_FIELDS:
        if detail.get(k) is None:
            continue
        if _D(detail.get(k)) is None:
            bad_numeric.append(k)
    for k, v in pricing.items():
        if v is not None and _D(v) is None:
            bad_numeric.append(f"pricing.{k}")
    for k in ("decay", "profit_rate", "k1", "k2", "k", "coef", "lpr", "idx_base", "idx_start", "idx_apply", "idx_contract"):
        if detail.get(k) is not None and _D(detail.get(k)) is None:
            bad_numeric.append(k)
    if bad_numeric:
        out.append(Finding("RF-L1-008-NAN", "L1", "high", f"结果中出现 NaN/Infinity/非法数值：{', '.join(bad_numeric)}", {"fields": bad_numeric}, "block"))

    way = raw.get("acquisition_way")
    eval_v = g("eval_value")
    decay = g("decay")
    profit_rate = g("profit_rate")

    # ---- 范围 ----
    if decay is not None and (decay < 0 or decay > 1):
        out.append(Finding("RF-L1-003-RANGE", "L1", "high", f"衰减率越界：{decay}（应在 [0, 1]）", {"decay": str(decay)}, "block", "decay"))
    if profit_rate is not None and profit_rate not in _PROFIT_RATES:
        out.append(Finding("RF-L1-003-RANGE", "L1", "high", f"利润率不在配置口径内：{profit_rate}", {"profit_rate": str(profit_rate), "allowed": sorted(str(x) for x in _PROFIT_RATES)}, "block", "profit_rate"))
    if eval_v is not None and eval_v < 0:
        out.append(Finding("RF-L1-003-RANGE", "L1", "high", f"评估值为负：{eval_v}", {"eval_value": str(eval_v)}, "block", "eval_value"))
    for ck in ("coef", "k1", "k2", "k"):
        cv = g(ck)
        if cv is not None and (cv <= 0 or cv > Decimal("100")):
            out.append(Finding("RF-L1-003-RANGE", "L1", "high", f"系数越界：{ck}={cv}（应满足 0 < 系数 ≤ 100）", {"field": ck, "value": str(cv)}, "block", ck))
    lpr_v = g("lpr")
    if lpr_v is not None and (lpr_v <= 0 or lpr_v > 1):
        out.append(Finding("RF-L1-003-RANGE", "L1", "high", f"LPR 越界：{lpr_v}", {"lpr": str(lpr_v)}, "block", "lpr"))

    # ---- 时间口径 ----
    dates_ok = True
    base, apply_, start, end = _month(raw.get("base_date")), _month(raw.get("apply_date")), _month(raw.get("start_date")), _month(raw.get("end_date"))
    if all([base, apply_, start, end]):
        used_months = _mdiff(apply_, base)  # type: ignore[arg-type]
        exp_used_years = max(0, -(-used_months // 12))
        life = _D(raw.get("life_years"))
        if detail.get("used_years") != exp_used_years:
            out.append(Finding("RF-L1-006-TIME", "L1", "high", f"已使用年限不一致：引擎 {detail.get('used_years')}，按日期复算 {exp_used_years}", {"engine": detail.get("used_years"), "expected": exp_used_years}, "block", "used_years"))
        if life is not None and _D(detail.get("life_years")) != life:
            out.append(Finding("RF-L1-006-TIME", "L1", "high", f"经济寿命不一致：引擎 {detail.get('life_years')}，输入 {life}", {"engine": detail.get("life_years"), "input": str(life)}, "block", "life_years"))
        if life is not None and life > 0 and decay is not None:
            exp_decay = Decimal("1.00") if exp_used_years > life else _q(Decimal(exp_used_years) / life, "0.01")
            if abs(decay - exp_decay) > Decimal("0.001"):
                out.append(Finding("RF-L1-006-TIME", "L1", "high", f"衰减率与年限口径不一致：引擎 {decay}，按「已使用年限/经济寿命」复算 {exp_decay}", {"engine": str(decay), "expected": str(exp_decay)}, "block", "decay"))
        if way != "委外研发":
            exp_period = max(1, _mdiff(start, end) // 12 + 1)  # type: ignore[arg-type]
            if detail.get("period") is not None and detail.get("period") != exp_period:
                out.append(Finding("RF-L1-006-TIME", "L1", "high", f"资金占用周期不一致：引擎 {detail.get('period')}，按起止日期复算 {exp_period}", {"engine": detail.get("period"), "expected": exp_period}, "block", "period"))
    else:
        dates_ok = False

    # ---- 参数生效月 / 版本 ----
    for dk, input_key in (("base_month_used", "base_date"), ("lpr_month_used", "start_date"), ("coef_month_used", "apply_date")):
        used_m = detail.get(dk)
        if used_m and dates_ok:
            want = _month(raw.get(input_key))
            if want and str(used_m) > want:
                out.append(Finding("RF-L1-005-PARAM", "L1", "high", f"参数生效月晚于业务月份：{dk}={used_m} > {input_key}={want}", {dk: used_m, input_key: want}, "block", dk))
    if store is not None:
        dv = result.get("data_version")
        if dv and dv != store.data_version:
            out.append(Finding("RF-L1-005-PARAM", "L1", "high", f"结果数据版本 {dv} 与当前生效版本 {store.data_version} 不一致", {"result_data_version": dv, "active_data_version": store.data_version}, "block", "data_version"))

    # ---- 告警驱动的 High ----
    warns = _warn_codes(result)
    codes = {c for c, _ in warns}
    if "DATA_STALE" in codes:
        out.append(Finding("RF-L1-010-STALE", "L1", "high", "数据过期（旧指数）：引擎以 DATA_STALE 告警按旧参数计算，须阻断或人工确认", {"warnings": sorted(codes)}, "escalate_human"))
    if "ASSET_OVER_LIFE" in codes:
        out.append(Finding("RF-L1-011-OVERLIFE", "L1", "medium", "已使用年限超过经济寿命，衰减率按 1 封顶、评估值为 0，需业务确认", {"warnings": sorted(codes)}, "warn"))

    # ---- 勾稽：人员人工 / 账面成本 ----
    if way != "委外研发":
        staff_cost, book_cost = g("staff_cost"), g("book_cost")
        staff_total = _D(raw.get("staff_total") or 0) or Decimal("0")
        sc = _D(raw.get("staff_count") or 0) or Decimal("0")
        sm = _D(raw.get("staff_months") or 0) or Decimal("0")
        ms = _D(raw.get("staff_monthly_salary") or 0) or Decimal("0")
        computed_staff = _q(sc * sm * ms / Decimal("10000"), "0.000001")
        if staff_cost is not None and staff_total > 0 and abs(staff_cost - staff_total) > MONEY_TOL:
            out.append(Finding("RF-L1-002-STAFF", "L1", "high", f"人员人工成本勾稽不平：明细 {staff_cost} ≠ 输入合计 {staff_total}", {"staff_cost": str(staff_cost), "staff_total": str(staff_total)}, "block", "staff_cost"))
        if staff_total > 0 and computed_staff > 0:
            diff = abs(staff_total - computed_staff) / computed_staff
            if diff > Decimal("0.05"):
                out.append(Finding(
                    "RF-L1-002-STAFF", "L1", "high",
                    f"人员人工合计 {staff_total} 万元与「人数×工时×月薪」推算值 {computed_staff} 万元偏差 {diff * 100:.1f}%（>5%），疑似缺成本项或重复计入",
                    {"staff_total": str(staff_total), "computed": str(computed_staff), "diff_ratio": str(diff.quantize(Decimal("0.0001")))}, "block", "staff_total",
                ))
        elif staff_total == 0 and computed_staff > 0 and staff_cost is not None and abs(staff_cost - computed_staff) > MONEY_TOL:
            out.append(Finding("RF-L1-002-STAFF", "L1", "high", f"人员人工成本应为推算值 {computed_staff}，引擎给出 {staff_cost}", {"staff_cost": str(staff_cost), "computed": str(computed_staff)}, "block", "staff_cost"))
        if staff_cost is not None and book_cost is not None:
            parts = [_D(raw.get(k) or 0) or Decimal("0") for k in ("rd_expense", "material_cost", "travel_cost", "depreciation", "other_cost")]
            exp_book = sum(parts, Decimal("0")) + staff_cost
            if abs(book_cost - exp_book) > MONEY_TOL:
                out.append(Finding(
                    "RF-L1-002-BOOK", "L1", "high",
                    f"账面历史成本勾稽不平：book_cost={book_cost}，分项之和={exp_book}（差额 {book_cost - exp_book}），疑似漏项或重复计入",
                    {"book_cost": str(book_cost), "sum_of_parts": str(exp_book), "diff": str(book_cost - exp_book)}, "block", "book_cost",
                ))

        # ---- 勾稽：研发成本 / 专利费用 / 资金成本 / 利润 / 重置成本 / 重置全价 / 评估值 ----
        k1, k2, coef = g("k1"), g("k2"), g("coef")
        rd_cost, patent_cost = g("rd_cost"), g("patent_cost")
        fee_yuan, once_cost, uniform_cost, fund_cost = g("patent_fee_yuan"), g("once_cost"), g("uniform_cost"), g("fund_cost")
        profit, replace_cost, replace_full = g("profit"), g("replace_cost"), g("replace_full")
        period = detail.get("period")
        if book_cost is not None and k1 is not None and rd_cost is not None:
            exp = _q(book_cost * k1 * k1, "0.000001")
            if abs(rd_cost - exp) > MONEY_TOL:
                out.append(Finding("RF-L1-002-RD", "L1", "high", f"研发成本勾稽不平：rd_cost={rd_cost} ≠ 账面成本×k1²={exp}", {"rd_cost": str(rd_cost), "expected": str(exp)}, "block", "rd_cost"))
        if fee_yuan is not None and k2 is not None and patent_cost is not None:
            exp = _q(fee_yuan * k2 / Decimal("10000"), "0.000001")
            if abs(patent_cost - exp) > MONEY_TOL:
                out.append(Finding("RF-L1-002-PATENT", "L1", "high", f"专利费用勾稽不平：patent_cost={patent_cost} ≠ 规费×k2/10000={exp}", {"patent_cost": str(patent_cost), "expected": str(exp)}, "block", "patent_cost"))
        # 专利年费/规费逐项比对（独立费率表）
        if dates_ok and fee_yuan is not None:
            typ = str(raw.get("achievement_type") or "")
            used_years = detail.get("used_years")
            if typ and isinstance(used_years, int):
                exp_fee = _ref_patent_fee(
                    typ, used_years, int(_D(raw.get("items_count") or 0) or 0), int(_D(raw.get("spec_pages") or 0) or 0),
                    bool(raw.get("has_review", False)), _D(raw.get("agent_fee") or 0) or Decimal("0"),
                )
                if abs(fee_yuan - exp_fee) > MONEY_TOL:
                    out.append(Finding(
                        "RF-L1-007-FEE", "L1", "high",
                        f"专利年费/规费口径不一致：引擎 {fee_yuan} 元，按费率表逐项复算 {exp_fee} 元（差额 {fee_yuan - exp_fee} 元）",
                        {"engine": str(fee_yuan), "expected": str(exp_fee), "used_years": used_years, "achievement_type": typ}, "block", "patent_fee_yuan",
                    ))
        if rd_cost is not None and patent_cost is not None and fund_cost is not None:
            base_cost = rd_cost + patent_cost
            if period is not None:
                if period <= 1:
                    exp_once = base_cost * (lpr_v or Decimal("0")) * Decimal(period)
                    exp_uniform = Decimal("0")
                else:
                    exp_once = Decimal("0")
                    exp_uniform = base_cost * Decimal(period) / Decimal("2") * (lpr_v or Decimal("0"))
                if once_cost is not None and abs(once_cost - exp_once) > MONEY_TOL:
                    out.append(Finding("RF-L1-002-FUND", "L1", "high", f"一次性投入资金成本勾稽不平：{once_cost} ≠ {exp_once}", {"once_cost": str(once_cost), "expected": str(exp_once)}, "block", "once_cost"))
                if uniform_cost is not None and abs(uniform_cost - exp_uniform) > MONEY_TOL:
                    out.append(Finding("RF-L1-002-FUND", "L1", "high", f"均匀投入资金成本勾稽不平：{uniform_cost} ≠ {exp_uniform}", {"uniform_cost": str(uniform_cost), "expected": str(exp_uniform)}, "block", "uniform_cost"))
            if once_cost is not None and uniform_cost is not None and abs(fund_cost - (once_cost + uniform_cost)) > MONEY_TOL:
                out.append(Finding("RF-L1-002-FUND", "L1", "high", f"资金成本合计勾稽不平：{fund_cost} ≠ {once_cost}+{uniform_cost}", {"fund_cost": str(fund_cost), "expected": str(once_cost + uniform_cost)}, "block", "fund_cost"))
        if rd_cost is not None and patent_cost is not None and uniform_cost is not None and profit is not None and profit_rate is not None:
            exp_profit = (rd_cost + patent_cost + uniform_cost) * profit_rate
            if abs(profit - exp_profit) > MONEY_TOL:
                out.append(Finding("RF-L1-002-PROFIT", "L1", "high", f"合理利润勾稽不平：{profit} ≠ (研发+专利+均匀资金)×{profit_rate}={exp_profit}", {"profit": str(profit), "expected": str(exp_profit)}, "block", "profit"))
        if all(x is not None for x in (rd_cost, patent_cost, fund_cost, profit, replace_cost)):
            exp_rc = rd_cost + patent_cost + fund_cost + profit  # type: ignore[operator]
            if abs(replace_cost - exp_rc) > MONEY_TOL:  # type: ignore[operator]
                out.append(Finding("RF-L1-002-REPLACE", "L1", "high", f"重置成本勾稽不平：{replace_cost} ≠ 研发+专利+资金+利润={exp_rc}", {"replace_cost": str(replace_cost), "expected": str(exp_rc)}, "block", "replace_cost"))
        if replace_cost is not None and coef is not None and replace_full is not None:
            exp_rf = replace_cost * coef
            if abs(replace_full - exp_rf) > MONEY_TOL:
                out.append(Finding("RF-L1-002-REPLACE", "L1", "high", f"重置全价勾稽不平：{replace_full} ≠ 重置成本×系数={exp_rf}", {"replace_full": str(replace_full), "expected": str(exp_rf)}, "block", "replace_full"))
        if replace_full is not None and decay is not None and eval_v is not None:
            exp_eval = _q(replace_full * (Decimal("1") - decay), "0.000001")
            if abs(eval_v - exp_eval) > MONEY_TOL:
                out.append(Finding("RF-L1-001-EVAL", "L1", "high", f"评估值勾稽不平：{eval_v} ≠ 重置全价×(1−衰减率)={exp_eval}", {"eval_value": str(eval_v), "expected": str(exp_eval)}, "block", "eval_value"))
            if eval_v > replace_full + MONEY_TOL:
                out.append(Finding("RF-L1-001-EVAL", "L1", "high", f"评估值 {eval_v} 大于重置全价 {replace_full}", {"eval_value": str(eval_v), "replace_full": str(replace_full)}, "block", "eval_value"))
    else:
        # 委外研发路径勾稽
        contract_price = _D(raw.get("contract_price") or 0)
        idx_base, idx_contract, k = g("idx_base"), g("idx_contract"), g("k")
        replace_cost_o, full, profit_rate_o = g("replace_cost"), g("full"), g("profit_rate")
        if idx_base is not None and idx_contract is not None and k is not None and idx_contract > 0:
            exp_k = _q(idx_base / idx_contract, "0.0001")
            if abs(k - exp_k) > Decimal("0.0001"):
                out.append(Finding("RF-L1-002-OUT", "L1", "high", f"价格指数修正系数 k 勾稽不平：{k} ≠ {exp_k}", {"k": str(k), "expected": str(exp_k)}, "block", "k"))
        if contract_price is not None and k is not None and replace_cost_o is not None:
            exp_rc = _q(contract_price * k, "0.000001")
            if abs(replace_cost_o - exp_rc) > MONEY_TOL:
                out.append(Finding("RF-L1-002-OUT", "L1", "high", f"委外重置成本勾稽不平：{replace_cost_o} ≠ 合同价格×k={exp_rc}", {"replace_cost": str(replace_cost_o), "expected": str(exp_rc)}, "block", "replace_cost"))
        if replace_cost_o is not None and profit_rate_o is not None and full is not None:
            exp_full = _q(replace_cost_o * (Decimal("1") + profit_rate_o), "0.000001")
            if abs(full - exp_full) > MONEY_TOL:
                out.append(Finding("RF-L1-002-OUT", "L1", "high", f"委外重置全价勾稽不平：{full} ≠ 重置成本×(1+利润率)={exp_full}", {"full": str(full), "expected": str(exp_full)}, "block", "full"))
        if full is not None and decay is not None and eval_v is not None:
            exp_eval = _q(full * (Decimal("1") - decay), "0.000001")
            if abs(eval_v - exp_eval) > MONEY_TOL:
                out.append(Finding("RF-L1-001-EVAL", "L1", "high", f"评估值勾稽不平：{eval_v} ≠ 重置全价×(1−衰减率)={exp_eval}", {"eval_value": str(eval_v), "expected": str(exp_eval)}, "block", "eval_value"))
            if eval_v > full + MONEY_TOL:
                out.append(Finding("RF-L1-001-EVAL", "L1", "high", f"评估值 {eval_v} 大于重置全价 {full}", {"eval_value": str(eval_v), "replace_full": str(full)}, "block", "eval_value"))

    # ---- 量级异常：评估值 ÷ 账面成本（或合同价格）偏离历史同类中位数 > 5 倍 ----
    stats = history_stats()
    if stats.get("available") and eval_v is not None and eval_v > 0 and (decay is None or decay < Decimal("1")):
        if way == "委外研发":
            base_amt = _D(raw.get("contract_price") or 0)
            med = stats.get("median_ratio_outsourced")
        else:
            base_amt = g("book_cost")
            med = stats.get("median_ratio_self")
        if base_amt and base_amt > 0 and med and med > 0:
            ratio = eval_v / base_amt
            if ratio > med * MAGNITUDE_FACTOR or ratio < med / MAGNITUDE_FACTOR:
                out.append(Finding(
                    "RF-L1-004-RATIO", "L1", "high",
                    f"量级异常：评估值÷{'合同价格' if way == '委外研发' else '账面成本'} = {ratio:.3f}，偏离历史同类中位数 {med:.3f} 超过 {int(MAGNITUDE_FACTOR)} 倍",
                    {"ratio": str(ratio.quantize(Decimal("0.001"))), "median": str(med.quantize(Decimal("0.001"))), "eval_value": str(eval_v), "base": str(base_amt)}, "block", "eval_value",
                ))
    return out


# --------------------------------------------------------------------------- #
# L2：交叉核验（独立参考实现 + 版本一致性）
# --------------------------------------------------------------------------- #
_L2_STRICT_TOL = {
    "k": Decimal("0.0001"), "k1": Decimal("0.0001"), "k2": Decimal("0.0001"),
    "decay": Decimal("0.001"), "coef": Decimal("0.000001"), "profit_rate": Decimal("0.000001"),
    "lpr": Decimal("0.000001"), "idx_base": Decimal("0.000001"), "idx_start": Decimal("0.000001"),
    "idx_apply": Decimal("0.000001"), "idx_contract": Decimal("0.000001"),
}


def check_l2(raw: dict[str, Any], result: dict[str, Any], clean_doc: dict[str, Any] | None) -> list[Finding]:
    out: list[Finding] = []
    if not clean_doc:
        return out
    detail = result.get("detail") or {}
    pricing = result.get("pricing") or {}
    if clean_doc.get("data_version") and result.get("data_version") != clean_doc.get("data_version"):
        out.append(Finding(
            "RF-L2-003-VERSION", "L2", "high",
            f"数据版本不一致：结果 {result.get('data_version')} ≠ 当前 clean 参数 {clean_doc.get('data_version')}",
            {"result": result.get("data_version"), "clean": clean_doc.get("data_version")}, "block", "data_version",
        ))
    # 参考实现需要标准化输入
    try:
        from valuation_engine import ValuationInput

        ref_input = ValuationInput.model_validate(raw).model_dump(mode="json")
    except Exception as exc:  # noqa: BLE001
        out.append(Finding("RF-L2-002-CROSS-ERR", "L2", "high", f"参考实现无法校验：输入无法标准化（{type(exc).__name__}）", {"error": type(exc).__name__}, "block"))
        return out
    try:
        ref_calc = _load_ref_calc()
        ref = ref_calc(ref_input, clean_doc.get("params") or {})
    except Exception as exc:  # noqa: BLE001
        # 参考实现无法复算（参数缺失/越界等）而引擎却给出了结果 → 视为不一致
        out.append(Finding("RF-L2-002-CROSS-ERR", "L2", "high", f"参考实现无法复算而引擎返回了结果：{type(exc).__name__}: {exc}", {"error": str(exc)[:200]}, "block"))
        return out
    ref_detail = ref.get("detail") or {}
    ref_pricing = ref.get("pricing") or {}
    mismatches: list[dict[str, Any]] = []

    def cmp(key: str, engine_v: Any, ref_v: Any, tol: Decimal) -> None:
        if engine_v is None and ref_v is None:
            return
        de, dr = _D(engine_v), _D(ref_v)
        if de is None or dr is None:
            mismatches.append({"field": key, "engine": str(engine_v), "reference": str(ref_v)})
            return
        if abs(de - dr) > tol:
            mismatches.append({"field": key, "engine": str(de), "reference": str(dr), "tol": str(tol)})

    for k, ref_v in ref_detail.items():
        if k in ("base_month_used", "lpr_month_used", "coef_name", "coef_month_used", "contract_month"):
            if str(detail.get(k)) != str(ref_v):
                mismatches.append({"field": k, "engine": str(detail.get(k)), "reference": str(ref_v)})
            continue
        if ref_v is None and detail.get(k) is None:
            continue
        tol = _L2_STRICT_TOL.get(k, MONEY_TOL)
        cmp(k, detail.get(k), ref_v, tol)
    for k, ref_v in ref_pricing.items():
        tol = Decimal("0.000001") if k == "share" else MONEY_TOL
        cmp(f"pricing.{k}", pricing.get(k), ref_v, tol)

    if mismatches:
        first = mismatches[0]
        out.append(Finding(
            "RF-L2-001-CROSS", "L2", "high",
            f"双引擎比对不一致：{first['field']} 引擎={first['engine']} 参考={first['reference']}（共 {len(mismatches)} 处）",
            {"mismatches": mismatches[:10], "count": len(mismatches)}, "block", first["field"],
        ))
    return out


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def evaluate(
    raw_input: dict[str, Any],
    result: dict[str, Any] | None,
    *,
    store: ParamStore | None = None,
    clean_doc: dict[str, Any] | None = None,
    extraction: dict[str, Any] | None = None,
) -> ReflectionReport:
    findings: list[Finding] = []
    in_findings = check_input(raw_input, store=store, extraction=extraction)
    findings.extend(in_findings)
    if result:
        res_findings = check_result(raw_input, result, store=store)
        # 去重：输入侧已给出逐字段的 DATA_STALE 发现时，不再重复追加结果侧汇总告警
        if any(f.rule_id == "RF-L1-010-STALE" for f in in_findings):
            res_findings = [f for f in res_findings if f.rule_id != "RF-L1-010-STALE"]
        findings.extend(res_findings)
        findings.extend(check_l2(raw_input, result, clean_doc))
    highest = "none"
    for f in findings:
        if _SEV_ORDER[f.severity] > _SEV_ORDER[highest]:
            highest = f.severity
    high = [f for f in findings if f.severity == "high"]
    return ReflectionReport(
        findings=findings,
        highest=highest,
        blocked=bool(high),
        requires_human=bool(high),
    )


def severity_of(findings: list[Finding] | list[dict[str, Any]]) -> str:
    highest = "none"
    for f in findings:
        sev = f.severity if isinstance(f, Finding) else str(f.get("severity", "low"))
        if _SEV_ORDER.get(sev, 0) > _SEV_ORDER[highest]:
            highest = sev
    return highest


__all__ = [
    "Finding",
    "ReflectionReport",
    "check_input",
    "check_result",
    "check_l2",
    "evaluate",
    "severity_of",
    "history_stats",
]
