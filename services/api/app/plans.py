"""Plan-and-Solve：计划结构、校验器与确定性模板计划（规划文档 §3）。

- 模板优先、LLM 兜底：模板计划永远可生成，LLM 计划必须通过 `validate_plan` 才被采纳；
- 校验器（§3.3）：工具必须在白名单内、depends_on 组成无环 DAG、步数 ≤ max_steps、
  必须包含终态步骤 `report_render`、数值只能来自引擎（禁止出现 `direct_output` 之类的「直接输出评估值」工具）；
- 不合法 → 调用方修复重试 1 次 → 仍不合法则回退模板计划并记录告警（见 orchestrator.planner）。
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# 工具白名单（与 tools.REGISTRY 对齐；"human_gate" 由 LangGraph 的 human_gate 节点实现，不进入 plan）
PLAN_TOOL_WHITELIST: frozenset[str] = frozenset(
    {
        "input_validate",
        "param_query",
        "valuation_calc",
        "compliance_check",
        "reflect_check",
        "history_query",
        "eval_create",
        "report_render",
        "doc_extract",
        "param_publish",
    }
)
TERMINAL_TOOL = "report_render"
FORBIDDEN_TOOLS: frozenset[str] = frozenset({"direct_output", "http_request", "sql_query", "shell", "llm_direct_answer"})
DEFAULT_MAX_STEPS = 12


class PlanConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_month: str | None = None
    engine_version: str = ""
    max_steps: int = DEFAULT_MAX_STEPS
    human_approval_required: bool = False
    require_report: bool = True


class PlanStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seq: int = Field(ge=1, le=64)
    name: str = Field(min_length=1, max_length=64)
    tool: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[int] = Field(default_factory=list)
    acceptance: str = Field(default="", max_length=200)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str
    intent: str = "cost_approach_valuation"
    goal: str = "完成成本法评估测算并生成报告草稿"
    constraints: PlanConstraints = Field(default_factory=PlanConstraints)
    plan: list[PlanStep] = Field(min_length=1)


def validate_plan(plan: Plan | dict[str, Any], *, max_steps: int | None = None) -> list[str]:
    """返回错误列表（空列表 = 合法）。"""
    errors: list[str] = []
    try:
        p = plan if isinstance(plan, Plan) else Plan.model_validate(plan)
    except Exception as exc:  # noqa: BLE001
        return [f"plan_schema_invalid: {exc}"]
    limit = max_steps or p.constraints.max_steps or DEFAULT_MAX_STEPS
    steps = p.plan
    if len(steps) > limit:
        errors.append(f"too_many_steps: {len(steps)} > {limit}")
    seqs = [s.seq for s in steps]
    if len(set(seqs)) != len(seqs):
        errors.append("duplicate_seq")
    seq_set = set(seqs)
    for s in steps:
        if s.tool in FORBIDDEN_TOOLS:
            errors.append(f"forbidden_tool: seq={s.seq} tool={s.tool}")
        elif s.tool not in PLAN_TOOL_WHITELIST:
            errors.append(f"unknown_tool: seq={s.seq} tool={s.tool}")
        for d in s.depends_on:
            if d not in seq_set:
                errors.append(f"unknown_dependency: seq={s.seq} depends_on={d}")
            if d == s.seq:
                errors.append(f"self_dependency: seq={s.seq}")
    # 无环检测（Kahn）
    indeg = {s.seq: 0 for s in steps}
    children: dict[int, list[int]] = {s.seq: [] for s in steps}
    for s in steps:
        for d in s.depends_on:
            if d in seq_set and d != s.seq:
                indeg[s.seq] += 1
                children[d].append(s.seq)
    queue = [q for q, n in indeg.items() if n == 0]
    visited = 0
    while queue:
        node = queue.pop()
        visited += 1
        for c in children[node]:
            indeg[c] -= 1
            if indeg[c] == 0:
                queue.append(c)
    if visited != len(steps):
        errors.append("cyclic_dependency")
    tools = {s.tool for s in steps}
    if p.constraints.require_report and TERMINAL_TOOL not in tools:
        errors.append("missing_terminal_report_render")
    if TERMINAL_TOOL in tools and "eval_create" not in tools:
        errors.append("missing_eval_create")
    if TERMINAL_TOOL in tools:
        terminal = next(s for s in steps if s.tool == TERMINAL_TOOL)
        for s in steps:
            if s.seq > terminal.seq and s.tool != TERMINAL_TOOL:
                errors.append(f"step_after_terminal: seq={s.seq}")
    if "valuation_calc" in tools and "reflect_check" in tools:
        calc_seq = min(s.seq for s in steps if s.tool == "valuation_calc")
        refl = next(s for s in steps if s.tool == "reflect_check")
        if calc_seq not in refl.depends_on and not any(
            calc_seq in s.depends_on for s in steps if s.seq in refl.depends_on or s.seq == calc_seq
        ):
            # 允许直接或间接依赖；只要求 reflect_check 排在 calc 之后
            if refl.seq <= calc_seq:
                errors.append("reflect_check_before_valuation_calc")
    return errors


def topo_order(plan: Plan) -> list[PlanStep]:
    """按 seq 升序返回步骤（depends_on 约束保证序号递增语义；与 validate_plan 的 DAG 检查配合）。"""
    return sorted(plan.plan, key=lambda s: s.seq)


def next_runnable(plan: Plan, completed_seqs: set[int], *, retry_seq: int | None = None) -> PlanStep | None:
    if retry_seq is not None:
        for s in plan.plan:
            if s.seq == retry_seq:
                return s
    for s in sorted(plan.plan, key=lambda x: x.seq):
        if s.seq in completed_seqs:
            continue
        if all(d in completed_seqs for d in s.depends_on):
            return s
    return None


def param_checks_for(input_data: dict[str, Any]) -> list[dict[str, str]]:
    """根据输入日期与取得方式生成参数查询清单（param_query 步骤参数）。"""
    def g(k: str) -> str | None:
        v = input_data.get(k)
        return str(v) if v else None

    way = str(input_data.get("acquisition_way") or "")
    base, start, apply_ = g("base_date"), g("start_date"), g("apply_date")
    contract = g("contract_date") or start
    checks: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(dataset: str, month: str | None, label: str) -> None:
        if not month:
            return
        key = (dataset, month)
        if key in seen:
            return
        seen.add(key)
        checks.append({"dataset": dataset, "month": month, "label": label})

    if way == "委外研发":
        add("price_index", base, "评估基准日价格指数")
        add("price_index", contract, "合同月份价格指数")
        return checks
    add("price_index", base, "评估基准日价格指数")
    add("price_index", start, "项目起始月价格指数")
    add("price_index", apply_, "申请月份价格指数")
    add("lpr_5y", start, "项目起始月 5 年期以上 LPR")
    add("nuclear", apply_, "申请月份技术交易修正系数")
    return checks


def template_plan(
    task_id: str,
    input_data: dict[str, Any],
    *,
    extraction: dict[str, Any] | None = None,
    doc_text: str | None = None,
    engine_version: str = "",
    max_steps: int = DEFAULT_MAX_STEPS,
) -> Plan:
    """确定性模板计划（纯表单路径 6 步；带文档时前置 doc_extract 共 7 步）。"""
    steps: list[PlanStep] = []
    seq = 1
    if doc_text:
        steps.append(
            PlanStep(
                seq=seq, name="文档抽取（数据通道）", tool="doc_extract",
                params={"text": "$doc_text"}, depends_on=[],
                acceptance="字段抽取完成，且提示注入检测已执行",
            )
        )
        seq += 1
    s_validate = seq
    steps.append(
        PlanStep(
            seq=seq, name="校验输入与合规规则", tool="input_validate",
            params={"input": "$input", "extraction": "$extraction"}, depends_on=[],
            acceptance="无 high 级校验错误",
        )
    )
    seq += 1
    s_param = seq
    steps.append(
        PlanStep(
            seq=seq, name="锁定参数版本", tool="param_query",
            params={"checks": "$param_checks"}, depends_on=[s_validate],
            acceptance="所需参数均存在且未过期（E2002/E2003 视为阻断）",
        )
    )
    seq += 1
    s_calc = seq
    steps.append(
        PlanStep(
            seq=seq, name="调用确定性计算引擎", tool="valuation_calc",
            params={"input": "$input"}, depends_on=[s_param],
            acceptance="引擎返回评估值、定价与测算步骤",
        )
    )
    seq += 1
    s_reflect = seq
    steps.append(
        PlanStep(
            seq=seq, name="反思自检（L1 规则 + L2 交叉核验）", tool="reflect_check",
            params={"input": "$input", "result": "$calc_result", "extraction": "$extraction"},
            depends_on=[s_calc],
            acceptance="问题清单无 high 级发现",
        )
    )
    seq += 1
    s_eval = seq
    steps.append(
        PlanStep(
            seq=seq, name="生成评估记录与审计链", tool="eval_create",
            params={"input": "$input"}, depends_on=[s_reflect],
            acceptance="评估记录落库且审计哈希链完整",
        )
    )
    seq += 1
    steps.append(
        PlanStep(
            seq=seq, name="生成报告草稿", tool="report_render",
            params={"ev_id": "$ev_id", "reflection": "$reflection", "extraction": "$extraction"},
            depends_on=[s_eval],
            acceptance="报告草稿生成，sha256 入库，可下载",
        )
    )
    return Plan(
        task_id=task_id,
        intent="cost_approach_valuation",
        goal="成本法评估：校验 → 锁参 → 计算 → 反思 → 落库 → 报告草稿",
        constraints=PlanConstraints(
            base_month=str(input_data.get("base_date") or "") or None,
            engine_version=engine_version,
            max_steps=max_steps,
            human_approval_required=False,
        ),
        plan=steps,
    )


__all__ = [
    "DEFAULT_MAX_STEPS",
    "FORBIDDEN_TOOLS",
    "PLAN_TOOL_WHITELIST",
    "TERMINAL_TOOL",
    "Plan",
    "PlanConstraints",
    "PlanStep",
    "next_runnable",
    "param_checks_for",
    "template_plan",
    "topo_order",
    "validate_plan",
]