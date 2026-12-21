"""Agent 工具集（ReAct 动作集合）：每个工具声明权限点、超时、是否只读、参数/输出 schema。

工具 handler 只做业务；鉴权 / 限流 / 幂等 / 超时 / 审计由 `gateway.ToolGateway` 统一包裹（固定 8 步）。
所有 handler 返回可 JSON 序列化的 dict；业务性失败抛 `ToolBusinessError(code, message, details)`。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from valuation_engine import (
    DataUnavailableError,
    EngineError,
    InputValidationError,
    ParamStore,
    ValuationInput,
    calculate,
)
from valuation_engine.months import normalize_month

from . import db, doc_extract, faults, reflection, reporting
from .errors import AuditUnavailable


class ToolBusinessError(Exception):
    """工具业务性失败（可预期、有稳定错误码）。"""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class ToolDenied(Exception):
    """工具内对象级越权（如跨租户访问对象）。"""

    def __init__(self, reason: str, message: str = "越权访问") -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass
class ToolContext:
    """单次工具调用的运行上下文（由编排器构造，不含任何凭证）。"""

    db_path: str
    params_store: ParamStore
    clean_doc: dict[str, Any] | None
    user_id: str
    role: str
    tenant_id: str
    run_id: str | None = None
    step_seq: int | None = None
    request_id: str | None = None
    doc_text: str | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    permission: str
    read_only: bool
    uses_idempotency: bool
    timeout_ms: int
    input_model: type[BaseModel]
    output_model: type[BaseModel] | None
    handler: Callable[[ToolContext, Any], dict[str, Any]]
    description: str = ""
    allowed_status: dict[str, int] = field(default_factory=dict)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _canonical_hash(obj: Any) -> str:
    return hashlib.sha256(_dumps(obj).encode("utf-8")).hexdigest()


def _validation_error(exc: ValidationError, default_code: str = "E1002") -> ToolBusinessError:
    errors = exc.errors()
    first = errors[0] if errors else {}
    loc = ".".join(str(x) for x in first.get("loc", [])) or None
    msg = str(first.get("msg", "参数校验失败"))
    code = "E1001" if first.get("type") == "missing" else default_code
    return ToolBusinessError(code, f"{'参数 ' + loc + '：' if loc else ''}{msg}", {"field": loc, "errors": [
        {"loc": ".".join(str(x) for x in e.get("loc", [])), "msg": str(e.get("msg")), "type": e.get("type")} for e in errors[:8]
    ]})


# --------------------------------------------------------------------------- #
# 参数模型
# --------------------------------------------------------------------------- #
class InputValidateParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: dict[str, Any]
    extraction: dict[str, Any] | None = None


class ParamCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset: Literal["price_index", "lpr_5y", "nuclear"]
    month: str
    label: str = ""


class ParamQueryParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    checks: list[ParamCheck] = Field(min_length=1, max_length=20)


class ValuationCalcParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: dict[str, Any]


class ComplianceCheckParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: dict[str, Any]
    extraction: dict[str, Any] | None = None


class ReflectCheckParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: dict[str, Any]
    result: dict[str, Any] | None = None
    extraction: dict[str, Any] | None = None


class HistoryQueryParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    acquisition_way: str | None = None


class EvalCreateParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: dict[str, Any]


class ReportRenderParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ev_id: str | None = None
    reflection: dict[str, Any] | None = None
    extraction: dict[str, Any] | None = None


class ParamPublishParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data_version: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=500)
    payload: dict[str, Any] = Field(default_factory=dict)
    effective_from: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    effective_until: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class DocExtractParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=200_000)
    file_name: str = Field(default="", max_length=200)


# --------------------------------------------------------------------------- #
# 输出模型（执行后结果校验 / 脱敏）
# --------------------------------------------------------------------------- #
class InputValidateOutput(BaseModel):
    model_config = ConfigDict(extra="allow")
    findings: list[dict[str, Any]]
    highest: Literal["none", "low", "medium", "high"]
    blocked: bool


class ParamQueryOutput(BaseModel):
    model_config = ConfigDict(extra="allow")
    data_version: str
    values: list[dict[str, Any]]


class ValuationCalcOutput(BaseModel):
    model_config = ConfigDict(extra="allow")
    ok: bool
    engine_version: str
    data_version: str
    detail: dict[str, Any]
    pricing: dict[str, Any]
    steps: list[dict[str, Any]]


class ReflectCheckOutput(BaseModel):
    model_config = ConfigDict(extra="allow")
    findings: list[dict[str, Any]]
    highest: str
    blocked: bool
    requires_human: bool


class EvalCreateOutput(BaseModel):
    model_config = ConfigDict(extra="allow")
    ev_id: str
    status: str
    eval_value: str


class ReportRenderOutput(BaseModel):
    model_config = ConfigDict(extra="allow")
    report_id: str
    status: str
    sha256: str
    download_url: str


# --------------------------------------------------------------------------- #
# handler 实现
# --------------------------------------------------------------------------- #
def _params_io_guard() -> None:
    if faults.controller().hit("params_io"):
        raise ToolBusinessError("E2001", "参数层读取失败（故障注入）：已返回明确错误码，而非空值")


def _engine_error(exc: EngineError) -> ToolBusinessError:
    return ToolBusinessError(getattr(exc, "code", "E3000") or "E3000", str(getattr(exc, "message", exc)), getattr(exc, "details", {}) or {})


def handle_input_validate(ctx: ToolContext, params: InputValidateParams) -> dict[str, Any]:
    try:
        ValuationInput.model_validate(params.input)
    except ValidationError as exc:
        raise _validation_error(exc, "E1002") from None
    findings = reflection.check_input(params.input, store=ctx.params_store, extraction=params.extraction)
    dicts = [f.to_dict() for f in findings]
    highest = reflection.severity_of(dicts)
    return {"findings": dicts, "highest": highest, "blocked": highest == "high", "checked_fields": len(params.input)}


def _stringify(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _stringify(x) for k, x in v.items()}
    if isinstance(v, Decimal):
        return str(v)
    return v


def handle_param_query(ctx: ToolContext, params: ParamQueryParams) -> dict[str, Any]:
    _params_io_guard()
    store = ctx.params_store
    values: list[dict[str, Any]] = []
    for chk in params.checks:
        try:
            m = normalize_month(chk.month)
        except ValueError as exc:
            raise ToolBusinessError("E1002", f"参数月份格式非法：{chk.label or chk.dataset}={chk.month}", {"field": chk.label or chk.dataset}) from exc
        earliest, latest = store.available_range(chk.dataset)
        if m > latest:
            raise ToolBusinessError(
                "E2002",
                f"参数 {chk.dataset} 数据过期：{chk.label or chk.dataset} 需要 {m}，最新生效月 {latest}",
                {"dataset": chk.dataset, "month": m, "latest": latest, "label": chk.label},
            )
        if m < earliest or not store.has_month(chk.dataset, m):
            raise ToolBusinessError(
                "E2003",
                f"参数 {chk.dataset} 缺失月份 {m}（{chk.label or chk.dataset}，可用 {earliest} ~ {latest}）",
                {"dataset": chk.dataset, "month": m, "available": [earliest, latest], "label": chk.label},
            )
        val = store.get_exact(chk.dataset, m)
        values.append({"dataset": chk.dataset, "month": m, "label": chk.label, "value": _stringify(val)})
    return {"data_version": store.data_version, "values": values}


def handle_valuation_calc(ctx: ToolContext, params: ValuationCalcParams) -> dict[str, Any]:
    _params_io_guard()
    try:
        inp = ValuationInput.model_validate(params.input)
    except ValidationError as exc:
        raise _validation_error(exc, "E1002") from None
    try:
        result = calculate(inp, ctx.params_store)
    except (InputValidationError, DataUnavailableError, EngineError) as exc:
        raise _engine_error(exc) from None
    return result.model_dump(mode="json")


def handle_compliance_check(ctx: ToolContext, params: ComplianceCheckParams) -> dict[str, Any]:
    return handle_input_validate(ctx, InputValidateParams(input=params.input, extraction=params.extraction))


def handle_reflect_check(ctx: ToolContext, params: ReflectCheckParams) -> dict[str, Any]:
    rep = reflection.evaluate(
        params.input, params.result, store=ctx.params_store, clean_doc=ctx.clean_doc, extraction=params.extraction,
    )
    return rep.to_dict()


def handle_history_query(ctx: ToolContext, params: HistoryQueryParams) -> dict[str, Any]:
    stats = reflection.history_stats()
    if not stats.get("available"):
        return {"available": False}
    out: dict[str, Any] = {
        "available": True,
        "count": stats["count"],
        "median_ratio_self": str(stats["median_ratio_self"]) if stats.get("median_ratio_self") is not None else None,
        "median_ratio_outsourced": str(stats["median_ratio_outsourced"]) if stats.get("median_ratio_outsourced") is not None else None,
        "max_cost": {k: str(v) for k, v in stats["max_cost"].items()},
    }
    if params.acquisition_way:
        out["filter"] = {"acquisition_way": params.acquisition_way}
    return out


def handle_eval_create(ctx: ToolContext, params: EvalCreateParams) -> dict[str, Any]:
    _params_io_guard()
    try:
        inp = ValuationInput.model_validate(params.input)
    except ValidationError as exc:
        raise _validation_error(exc, "E1002") from None
    try:
        result = calculate(inp, ctx.params_store)
    except (InputValidationError, DataUnavailableError, EngineError) as exc:
        raise _engine_error(exc) from None
    ev_id = "ev_" + uuid.uuid4().hex[:12]
    input_json = inp.model_dump(mode="json")
    result_json = result.model_dump(mode="json")
    try:
        audit_id, _ = db.create_evaluation_atomic(
            ctx.db_path,
            ev_id=ev_id, tenant_id=ctx.tenant_id, created_by=ctx.user_id, status="draft",
            engine_version=result.engine_version, data_version=result.data_version,
            input_data=input_json, result_data=result_json, eval_value=str(result.detail.eval_value),
            request_id=ctx.request_id, idempotency_key=f"agent:{ctx.run_id}" if ctx.run_id else None,
            actor_role=ctx.role,
            audit_detail={
                "source": "agent_run", "run_id": ctx.run_id,
                "eval_value": str(result.detail.eval_value),
                "engine_version": result.engine_version, "data_version": result.data_version,
                "warnings": [w.code for w in result.warnings],
            },
        )
    except AuditUnavailable as exc:
        raise ToolBusinessError("E4001", "审计链不可写，评估落库已回滚（fail-closed）", {}) from exc
    return {
        "ev_id": ev_id, "status": "draft", "eval_value": str(result.detail.eval_value),
        "engine_version": result.engine_version, "data_version": result.data_version,
        "request_id": ctx.request_id, "audit_id": audit_id,
    }


def handle_report_render(ctx: ToolContext, params: ReportRenderParams) -> dict[str, Any]:
    ev_id = params.ev_id
    input_data: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    if ev_id:
        row = db.get_evaluation(ctx.db_path, ev_id)
        if row is None:
            raise ToolBusinessError("E1004", f"评估记录不存在：{ev_id}", {"ev_id": ev_id})
        if row["tenant_id"] != ctx.tenant_id:
            raise ToolDenied("cross_tenant_object", "越权访问其他租户的评估记录")
        input_data = json.loads(row["input_json"])
        result = json.loads(row["result_json"])
    if input_data is None or result is None:
        raise ToolBusinessError("E1004", "report_render 需要已落库的 ev_id（评估值只能来自引擎）", {})
    try:
        return reporting.render_report(
            ctx.db_path, input_data=input_data, result=result, reflection=params.reflection,
            extraction=params.extraction, ev_id=ev_id, run_id=ctx.run_id,
            tenant_id=ctx.tenant_id, created_by=ctx.user_id,
        )
    except reporting.ReportRenderError as exc:
        raise ToolBusinessError(exc.code, exc.message, exc.details) from exc


def handle_param_publish(ctx: ToolContext, params: ParamPublishParams) -> dict[str, Any]:
    release_id = "pr_" + uuid.uuid4().hex[:12]
    db.insert_param_release(
        ctx.db_path, release_id=release_id, tenant_id=ctx.tenant_id, data_version=params.data_version,
        payload=params.payload or {}, note=params.note, created_by=ctx.user_id,
        effective_from=params.effective_from, effective_until=params.effective_until,
    )
    return {
        "release_id": release_id, "data_version": params.data_version, "status": "draft",
        "created_by": ctx.user_id, "requires_second_approver": True,
        "note": "参数发布为高危写操作：需另一名管理员（非创建人）批准后生效",
    }


def handle_doc_extract(ctx: ToolContext, params: DocExtractParams) -> dict[str, Any]:
    if faults.controller().hit("ocr_fail"):
        raise ToolBusinessError("E5004", "文档抽取服务不可用：请人工录入（降级路径）", {"degraded": "manual_entry"})
    out = doc_extract.extract_document(params.text, file_name=params.file_name)
    out["extracted_total"] = None
    out["invoice_total"] = None
    return out


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #
REGISTRY: dict[str, ToolSpec] = {
    "input_validate": ToolSpec(
        name="input_validate", permission="tool:input_validate", read_only=True, uses_idempotency=False,
        timeout_ms=1000, input_model=InputValidateParams, output_model=InputValidateOutput,
        handler=handle_input_validate, description="校验输入模型 + L1 输入侧合规规则",
    ),
    "param_query": ToolSpec(
        name="param_query", permission="tool:param_query", read_only=True, uses_idempotency=False,
        timeout_ms=2000, input_model=ParamQueryParams, output_model=ParamQueryOutput,
        handler=handle_param_query, description="按月份锁定参数版本（E2002 过期 / E2003 缺失）",
    ),
    "valuation_calc": ToolSpec(
        name="valuation_calc", permission="tool:valuation_calc", read_only=True, uses_idempotency=False,
        timeout_ms=1000, input_model=ValuationCalcParams, output_model=ValuationCalcOutput,
        handler=handle_valuation_calc, description="确定性成本法计算引擎（数值唯一来源）",
    ),
    "compliance_check": ToolSpec(
        name="compliance_check", permission="tool:compliance_check", read_only=True, uses_idempotency=False,
        timeout_ms=2000, input_model=ComplianceCheckParams, output_model=InputValidateOutput,
        handler=handle_compliance_check, description="合规规则检查（不要求输入通过模型校验）",
    ),
    "reflect_check": ToolSpec(
        name="reflect_check", permission="tool:reflect_check", read_only=True, uses_idempotency=False,
        timeout_ms=2000, input_model=ReflectCheckParams, output_model=ReflectCheckOutput,
        handler=handle_reflect_check, description="L1 规则自检 + L2 独立参考实现交叉核验",
    ),
    "history_query": ToolSpec(
        name="history_query", permission="tool:history_query", read_only=True, uses_idempotency=False,
        timeout_ms=2000, input_model=HistoryQueryParams, output_model=None,
        handler=handle_history_query, description="历史同类评估区间与量级基线",
    ),
    "eval_create": ToolSpec(
        name="eval_create", permission="tool:valuation_calc", read_only=False, uses_idempotency=True,
        timeout_ms=3000, input_model=EvalCreateParams, output_model=EvalCreateOutput,
        handler=handle_eval_create, description="写：评估记录 + 审计链同事务落库（幂等键 = run_id）",
    ),
    "report_render": ToolSpec(
        name="report_render", permission="tool:report_render", read_only=False, uses_idempotency=True,
        timeout_ms=30_000, input_model=ReportRenderParams, output_model=ReportRenderOutput,
        handler=handle_report_render, description="写产物：渲染报告草稿（幂等键 = run_id）",
    ),
    "param_publish": ToolSpec(
        name="param_publish", permission="tool:param_publish", read_only=False, uses_idempotency=True,
        timeout_ms=3000, input_model=ParamPublishParams, output_model=None,
        handler=handle_param_publish, description="高危写：参数发布草稿（需第二管理员复核，不可重试）",
    ),
    "doc_extract": ToolSpec(
        name="doc_extract", permission="tool:doc_extract", read_only=True, uses_idempotency=False,
        timeout_ms=30_000, input_model=DocExtractParams, output_model=None,
        handler=handle_doc_extract, description="可选适配器：文档字段抽取 + 提示注入检测（文档只作数据）",
    ),
}

__all__ = [
    "REGISTRY",
    "ToolBusinessError",
    "ToolContext",
    "ToolDenied",
    "ToolSpec",
    "canonical_hash",
]

canonical_hash = _canonical_hash