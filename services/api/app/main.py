"""科技成果评估平台 API（FastAPI）。

能力（Phase 1 基础 + AC-02 可靠性）：
- 确定性测算：POST /api/v1/evaluations/calc（唯一计算入口，直接调用 valuation_engine）
- 评估记录：创建 / 列表 / 详情 / 复核确认（租户隔离 + 对象级权限），业务写入与审计同事务
- 参数查询：GET /api/v1/params/{dataset}（精确月份，过期/缺失显式报错）
- 治理与审计：GET /api/v1/audit-logs（哈希链可校验）、GET /api/v1/dq/issues、GET /api/v1/meta
- 幂等：写接口支持 Idempotency-Key（相同 key + 相同请求体回放；不同请求体 409）
- 所有越权（403）与跨租户访问（404）均写审计链
- 降级：依赖故障统一 503/504 + 稳定错误码 + Retry-After；审计不可写时 fail-closed
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
import uuid
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from valuation_engine import (
    ENGINE_VERSION,
    DataUnavailableError,
    EngineError,
    InputValidationError,
    ParamStore,
    ValuationInput,
    calculate,
    get_default_store,
)
from valuation_engine.months import normalize_month
from valuation_engine.params import KNOWN_DATASETS

from . import alerts, config, db, faults, metrics, orchestrator, otel, param_pipeline, reporting, storage
from . import llm as llm_mod
from .errors import CalcTimeout, IdempotencyUnavailable, ServiceUnavailable
from .security import (
    ROLE_PERMISSIONS,
    OIDCConfig,
    Principal,
    get_principal,
    has_permission,
    load_tokens,
    record_denial,
    require_permission,
)

logger = logging.getLogger("valuation.api")


class EvaluationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: ValuationInput


class AgentRunRequest(BaseModel):
    """Agent 运行请求：纯表单路径只需要 input；文档抽取为可选适配器（doc_text / extraction）。"""

    model_config = ConfigDict(extra="forbid")
    input: dict[str, Any]
    extraction: dict[str, Any] | None = None
    doc_text: str | None = Field(default=None, max_length=200_000)


class AgentResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str = Field(default="approve", pattern="^(approve|reject)$")
    comment: str = Field(default="", max_length=500)


class ParamReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data_version: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=500)
    payload: dict[str, Any] = Field(default_factory=dict)
    effective_from: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    effective_until: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")

    @model_validator(mode="after")
    def _check_window(self):
        if self.effective_from and self.effective_until and self.effective_until < self.effective_from:
            raise ValueError("effective_until 不能早于 effective_from")
        return self


class ParamReleaseDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=500)


class ParamReleaseRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=500)


def _agent_summary(view: dict[str, Any]) -> dict[str, Any]:
    """把运行时视图压缩为稳定的响应摘要（不含参数原文以外的敏感信息）。"""
    run = view["run"]
    res = run.get("result") or {}
    err = run.get("error") or {}
    if not isinstance(res, dict):
        res = {}
    findings = res.get("findings") or (err.get("findings") if isinstance(err, dict) else None) or []
    return {
        "run_id": run["id"],
        "status": run["status"],
        "intent": run.get("intent"),
        "user_id": run.get("user_id"),
        "user_role": run.get("user_role"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "latency_ms": run.get("latency_ms"),
        "plan_version": run.get("plan_version"),
        "current_seq": run.get("current_seq"),
        "phase_ms": run.get("phase_ms") or {},
        "eval_value": res.get("eval_value"),
        "ev_id": res.get("ev_id"),
        "report_id": res.get("report_id"),
        "report_download_url": res.get("report_download_url"),
        "reflection": res.get("reflection"),
        "findings": findings,
        "rounds": res.get("rounds", (err.get("rounds") if isinstance(err, dict) else 0)),
        "error": err if isinstance(err, dict) and err else None,
        "human_payload": res.get("human_payload") if isinstance(res.get("human_payload"), dict) else None,
        "human_decision": res.get("human_decision"),
        "steps": [
            {"seq": st["seq"], "kind": st["kind"], "tool": st.get("tool_name"), "status": st["status"],
             "latency_ms": st.get("latency_ms"), "thought": st.get("thought_summary")}
            for st in view.get("steps", [])
        ],
        "tool_calls": len(view.get("tool_calls", [])),
    }


def _error_response(
    status_code: int,
    code: str,
    message: str,
    request_id: str | None,
    *,
    field: str | None = None,
    details: dict | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {"code": code, "message": message, "field": field, "details": details or {}},
            "request_id": request_id,
        },
        headers=headers,
    )


def _request_hash(obj: Any) -> str:
    """对归一化后的请求模型做规范化 JSON 哈希（字段顺序无关）。"""
    canonical = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _idempotency_precheck(request: Request, principal: Principal, endpoint: str, request_hash: str):
    """返回 (key, request_hash, replay_response)。无 Idempotency-Key 时三者均为 None。"""
    key = request.headers.get("Idempotency-Key")
    if not key:
        return None, None, None
    row = db.get_idempotency(request.app.state.db_path, principal.tenant_id, endpoint, key)
    if row is None:
        return key, request_hash, None
    if row["request_hash"] != request_hash:
        return key, request_hash, _error_response(
            409, "IDEMPOTENCY_CONFLICT", "相同 Idempotency-Key 对应的请求体不一致",
            request.state.request_id, details={"idempotency_key": key},
        )
    replay = JSONResponse(
        status_code=int(row["status_code"]),
        content=json.loads(row["response_json"]),
        headers={"X-Idempotent-Replay": "true"},
    )
    return key, request_hash, replay


def create_app(
    db_path: str | None = None,
    tokens: dict[str, Principal] | None = None,
    clean_dir: str | None = None,
    fault_spec: str | None = None,
    llm_client: Any = None,
    checkpoint_path: str | None = None,
    checkpoint_backend: str | None = None,
    checkpoint_dsn: str | None = None,
) -> FastAPI:
    otel.setup()
    app = FastAPI(
        title="科技成果评估平台 API",
        version="1.0.0",
        description="成本法自动测算 · 确定性引擎 · 审计链 · 故障降级（AC-02）· Agent 编排/反思/工具网关/报告（AC-03/04/06）",
    )
    resolved_db = str(db_path or config.db_path())
    # 先清空注入状态再初始化：避免上一次配置的剩余配额把 init_db 打断。
    # 注意传 ""（显式清空）而不是 None（None 表示「读 VALUATION_FAULTS 环境变量」）。
    faults.configure("", env=config.app_env())
    db.init_db(resolved_db)
    # 启动期补偿上次遗留的 outbox 任务（此时尚未启用故障注入，避免启动期 IO 消耗一次性注入配额）
    try:
        reporting.drain_outbox(resolved_db)
        reporting.check_outbox_backlog(resolved_db)
    except Exception:  # pragma: no cover - 补偿失败仅记录
        logger.exception("outbox drain at startup failed")
    # 故障注入在 init_db / 启动补偿之后配置：初始化不应消耗注入配额；prod 下配置即启动失败
    app.state.faults = faults.configure(fault_spec, env=config.app_env())
    app.state.db_path = resolved_db
    auth_config = OIDCConfig.from_env()
    app.state.auth_config = auth_config
    if tokens is not None:
        app.state.tokens = tokens
    elif auth_config.mode == "oidc":
        # 纯 OIDC 模式不要求配置静态 VALUATION_TOKENS
        app.state.tokens = {}
    else:
        app.state.tokens = load_tokens()
    app.state.params_store: ParamStore = get_default_store(config.params_path())
    app.state.clean_dir = str(clean_dir or config.clean_dir())
    app.state.clean_doc = json.loads(app.state.params_store.path.read_text(encoding="utf-8"))
    app.state.agent_runtime = orchestrator.AgentRuntime(
        db_path=resolved_db,
        params_store=app.state.params_store,
        clean_doc=app.state.clean_doc,
        llm_client=llm_client if llm_client is not None else llm_mod.get_client(),
        checkpoint_path=checkpoint_path,
        checkpoint_backend=checkpoint_backend,
        checkpoint_dsn=checkpoint_dsn,
    )

    # ------------------------------ 中间件：Request-Id 与耗时 ------------------------------ #
    def _route_label(request: Request, raw_path: str) -> str:
        route = request.scope.get("route")
        route_path = getattr(route, "path", None)
        if raw_path.startswith("/ui"):
            return "/ui"
        if route_path and route_path != "/":
            return route_path
        if raw_path in ("/", "/healthz", "/metrics"):
            return raw_path
        return "/__unmatched__"

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:16]}"
        request.state.request_id = rid
        start = time.perf_counter()
        method = request.method
        raw_path = request.url.path
        with otel.span(
            f"HTTP {method} {raw_path}",
            kind="server",
            attributes={"http.method": method, "http.target": raw_path, "valuation.request_id": rid},
            headers=request.headers,
        ) as sp:
            request.state.trace_id = sp.trace_id
            try:
                response = await call_next(request)
            except Exception:
                elapsed = time.perf_counter() - start
                label = _route_label(request, raw_path)
                if label != "/metrics":
                    metrics.observe_http(method, label, 500, elapsed)
                raise
            elapsed = time.perf_counter() - start
            label = _route_label(request, raw_path)
            sp.set_attribute("http.route", label)
            sp.set_attribute("http.status_code", response.status_code)
            params = request.scope.get("path_params") or {}
            if params.get("run_id"):
                sp.set_attribute("valuation.run_id", str(params["run_id"]))
            if sp.trace_id:
                sp.set_attribute("valuation.trace_id", sp.trace_id)
            if label != "/metrics":
                metrics.observe_http(method, label, response.status_code, elapsed)
            response.headers["X-Request-Id"] = rid
            response.headers["X-Elapsed-Ms"] = f"{elapsed * 1000:.2f}"
            if sp.trace_id:
                response.headers["X-Trace-Id"] = sp.trace_id
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "no-referrer")
            response.headers.setdefault("Cache-Control", "no-store")
            return response

    # ------------------------------ 统一错误处理 ------------------------------ #
    @app.exception_handler(EngineError)
    async def engine_error_handler(request: Request, exc: EngineError):
        status = 422 if isinstance(exc, InputValidationError) else 409
        return _error_response(
            status, exc.code, exc.message, getattr(request.state, "request_id", None),
            field=exc.field, details=exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        first = errors[0] if errors else {}
        loc = [str(x) for x in first.get("loc", []) if x != "body"]
        field = ".".join(loc) or None
        msg = first.get("msg", "请求体校验失败")
        compact = [
            {"loc": [str(x) for x in e.get("loc", [])], "msg": e.get("msg"), "type": e.get("type")}
            for e in errors[:10]
        ]
        return _error_response(
            422, "E1002", f"请求体校验失败：{field + '：' if field else ''}{msg}",
            getattr(request.state, "request_id", None), field=field, details={"errors": compact},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException):
        code_map = {401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 409: "CONFLICT"}
        code = code_map.get(exc.status_code, f"HTTP_{exc.status_code}")
        return _error_response(
            exc.status_code, code, str(exc.detail), getattr(request.state, "request_id", None),
            headers=getattr(exc, "headers", None),
        )

    # ------------------------------ 依赖故障降级（AC-02） ------------------------------ #
    @app.exception_handler(ServiceUnavailable)
    async def service_unavailable_handler(request: Request, exc: ServiceUnavailable):
        logger.warning(
            "DEGRADED code=%s status=%s path=%s detail=%s",
            exc.code, exc.status_code, request.url.path, exc.details,
        )
        return _error_response(
            exc.status_code, exc.code, exc.message, getattr(request.state, "request_id", None),
            details=exc.details, headers={"Retry-After": exc.retry_after},
        )

    @app.exception_handler(sqlite3.OperationalError)
    async def sqlite_error_handler(request: Request, exc: sqlite3.OperationalError):
        # 不把底层 SQLite 报文原样透出（可能含路径/表结构），只给稳定错误码
        reason = str(exc).split(" (fault")[0]
        logger.warning("STORAGE_ERROR path=%s reason=%s", request.url.path, reason)
        return _error_response(
            503, "E3001", "存储层暂不可用，请稍后重试", getattr(request.state, "request_id", None),
            details={"reason": reason}, headers={"Retry-After": "1"},
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception):  # pragma: no cover - 兜底
        rid = getattr(request.state, "request_id", None)
        logger.exception("UNHANDLED path=%s request_id=%s", request.url.path, rid)
        return _error_response(500, "E5000", "服务内部错误，请稍后重试（可用 request_id 追溯）", rid)

    # ------------------------------ 公共接口 ------------------------------ #
    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint(request: Request):
        """Prometheus 文本格式指标（P1-7）；设置 VALUATION_METRICS_TOKEN 时需 Bearer / X-Metrics-Token。"""
        expected = os.environ.get("VALUATION_METRICS_TOKEN", "").strip()
        if expected:
            auth = request.headers.get("Authorization", "")
            supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("X-Metrics-Token", "").strip()
            if not supplied or not hmac.compare_digest(supplied, expected):
                raise HTTPException(status_code=401, detail="metrics token 缺失或无效", headers={"WWW-Authenticate": "Bearer"})
        try:
            stats = reporting.outbox_stats(request.app.state.db_path)
            metrics.set_backlog(pending=stats["pending"], dead=stats["dead"], dead_letters=stats["dead_letters"])
        except Exception:  # pragma: no cover
            pass
        try:
            chain = db.verify_audit_chain(request.app.state.db_path)
            metrics.set_audit_chain_valid(bool(chain.get("valid")))
        except Exception:  # pragma: no cover
            pass
        body, ctype = metrics.render_metrics()
        return Response(content=body, media_type=ctype)

    @app.get("/healthz")
    def healthz(request: Request):
        runtime = getattr(request.app.state, "agent_runtime", None)
        gw = getattr(runtime, "gateway", None)
        body = {
            "status": "ok",
            "service": "valuation-api",
            "version": app.version,
            "engine_version": ENGINE_VERSION,
            "data_version": request.app.state.params_store.data_version,
            "observability": {
                "otel_enabled": otel.enabled(),
                "prometheus": metrics.PROMETHEUS_AVAILABLE,
                "metrics_path": "/metrics",
            },
            "limiter_backend": getattr(gw, "limiter_backend", None),
            "checkpointer_backend": getattr(runtime, "checkpointer_backend", None),
            "auth_mode": getattr(getattr(request.app.state, "auth_config", None), "mode", "token"),
            "object_store": storage.object_store_info(),
        }
        # 仅在非生产且启用注入时暴露（便于演练脚本断言注入已生效）；空则不下发该字段
        if request.app.state.faults.enabled():
            body["faults"] = request.app.state.faults.describe()
        return body

    @app.get("/api/v1/meta")
    def meta(request: Request, principal: Principal = Depends(get_principal)):
        clean_doc = request.app.state.clean_doc
        return {
            "engine_version": ENGINE_VERSION,
            "data_version": request.app.state.params_store.data_version,
            "quality": clean_doc.get("quality", {}),
            "coverage": clean_doc.get("meta", {}),
            "source": clean_doc.get("source", {}),
            "role": principal.role,
            "permissions": sorted(ROLE_PERMISSIONS.get(principal.role, set())),
        }

    @app.get("/api/v1/params/{dataset}")
    def get_param(
        dataset: str,
        request: Request,
        month: str = Query(..., description="YYYY-MM 或 YYYY.MM"),
        principal: Principal = Depends(require_permission("param:query", "param.query")),
    ):
        if dataset not in KNOWN_DATASETS:
            raise HTTPException(status_code=404, detail=f"未知参数集 {dataset}")
        if request.app.state.faults.hit("params_io"):
            raise EngineError("E2001", "参数层读取失败（故障注入）：已返回明确错误码，而非 500 或空值")
        try:
            m = normalize_month(month)
        except ValueError as exc:
            raise InputValidationError(str(exc), field="month") from exc
        store: ParamStore = request.app.state.params_store
        earliest, latest = store.available_range(dataset)
        if m < earliest:
            raise DataUnavailableError(
                f"参数 {dataset} 缺失月份 {m}（早于最早覆盖月 {earliest}）", field=dataset, code="E2003",
                details={"dataset": dataset, "month": m, "available": [earliest, latest]},
            )
        if m > latest:
            raise DataUnavailableError(
                f"参数 {dataset} 数据过期：请求 {m}，最新生效月 {latest}", field=dataset, code="E2002",
                details={"dataset": dataset, "month": m, "latest": latest},
            )
        val = store.get_exact(dataset, m)
        safe = {k: str(v) for k, v in val.items()} if isinstance(val, dict) else str(val)
        return JSONResponse(
            {"dataset": dataset, "month": m, "value": safe, "data_version": store.data_version}
        )

    # ------------------------------ 测算 ------------------------------ #
    @app.post("/api/v1/evaluations/calc")
    def calc(
        inp: ValuationInput,
        request: Request,
        principal: Principal = Depends(require_permission("calc:run", "calc.evaluation")),
    ):
        endpoint = "POST /api/v1/evaluations/calc"
        key, request_hash, replay = _idempotency_precheck(
            request, principal, endpoint, _request_hash(inp.model_dump(mode="json"))
        )
        if replay is not None:
            return replay

        started = time.perf_counter()
        delay_ms = request.app.state.faults.consume_value("calc_slow_ms")
        if delay_ms:
            time.sleep(delay_ms / 1000)
        if request.app.state.faults.hit("params_io"):
            raise EngineError("E2001", "参数层读取失败（故障注入）：已返回明确错误码，而非 500 或空值")
        result = calculate(inp, request.app.state.params_store)
        calc_ms = (time.perf_counter() - started) * 1000
        rid = request.state.request_id

        budget = config.calc_budget_ms()
        if budget and calc_ms > budget:
            db.append_audit(
                request.app.state.db_path,
                request_id=rid, tenant_id=principal.tenant_id, actor_id=principal.user_id,
                actor_role=principal.role, action="calc.evaluation", resource_type="calculation",
                resource_id=None, outcome="timeout",
                detail={"calc_ms": round(calc_ms, 3), "budget_ms": budget},
            )
            raise CalcTimeout(
                f"计算耗时 {calc_ms:.1f}ms 超出预算 {budget}ms，已中止本次返回",
                details={"calc_ms": round(calc_ms, 3), "budget_ms": budget},
            )

        audit_id, _ = db.append_audit(
            request.app.state.db_path,
            request_id=rid,
            tenant_id=principal.tenant_id,
            actor_id=principal.user_id,
            actor_role=principal.role,
            action="calc.evaluation",
            resource_type="calculation",
            resource_id=None,
            outcome="success",
            detail={
                "eval_value": str(result.detail.eval_value),
                "engine_version": result.engine_version,
                "data_version": result.data_version,
                "warnings": [w.code for w in result.warnings],
                "requires_confirmation": result.requires_confirmation,
                "calc_ms": round(calc_ms, 3),
            },
        )

        payload: dict[str, Any] = result.model_dump(mode="json")
        payload["request_id"] = rid
        payload["audit_id"] = audit_id
        payload["calc_ms"] = round(calc_ms, 3)
        # 服务端处理耗时口径（AC-05）：处理器入口 → 响应体就绪（含引擎计算、审计落库、结果序列化；不含网络/渲染/报告）
        elapsed_ms = (time.perf_counter() - started) * 1000
        payload["elapsed_ms"] = round(elapsed_ms, 3)
        headers: dict[str, str] = {}
        if key and request_hash:
            try:
                db.save_idempotency(
                    request.app.state.db_path, tenant_id=principal.tenant_id, endpoint=endpoint,
                    key=key, request_hash=request_hash, status_code=200, response=payload,
                )
            except IdempotencyUnavailable:
                # 业务结果有效，但幂等保证降级：必须显式标记，便于调用方决定是否重试
                headers["X-Idempotency-Degraded"] = "true"
        return JSONResponse(status_code=200, content=payload, headers=headers)

    # ------------------------------ 评估记录 ------------------------------ #
    @app.post("/api/v1/evaluations", status_code=201)
    def create_evaluation(
        body: EvaluationCreateRequest,
        request: Request,
        principal: Principal = Depends(require_permission("eval:create", "evaluation.create")),
    ):
        endpoint = "POST /api/v1/evaluations"
        key, request_hash, replay = _idempotency_precheck(
            request, principal, endpoint, _request_hash(body.input.model_dump(mode="json"))
        )
        if replay is not None:
            return replay

        rid = request.state.request_id
        started = time.perf_counter()
        delay_ms = request.app.state.faults.consume_value("calc_slow_ms")
        if delay_ms:
            time.sleep(delay_ms / 1000)
        if request.app.state.faults.hit("params_io"):
            raise EngineError("E2001", "参数层读取失败（故障注入）：已返回明确错误码，而非 500 或空值")
        result = calculate(body.input, request.app.state.params_store)
        budget = config.calc_budget_ms()
        calc_ms = (time.perf_counter() - started) * 1000
        if budget and calc_ms > budget:
            db.append_audit(
                request.app.state.db_path,
                request_id=rid, tenant_id=principal.tenant_id, actor_id=principal.user_id,
                actor_role=principal.role, action="evaluation.create", resource_type="evaluation",
                resource_id=None, outcome="timeout",
                detail={"calc_ms": round(calc_ms, 3), "budget_ms": budget},
            )
            raise CalcTimeout(
                f"计算耗时 {calc_ms:.1f}ms 超出预算 {budget}ms，已中止本次返回",
                details={"calc_ms": round(calc_ms, 3), "budget_ms": budget},
            )
        ev_id = "ev_" + uuid.uuid4().hex[:12]
        input_json = body.input.model_dump(mode="json")
        result_json = result.model_dump(mode="json")
        # 业务写入与审计同事务：审计不可写则整体回滚（fail-closed，不留半条记录）
        audit_id, _ = db.create_evaluation_atomic(
            request.app.state.db_path,
            ev_id=ev_id,
            tenant_id=principal.tenant_id,
            created_by=principal.user_id,
            status="draft",
            engine_version=result.engine_version,
            data_version=result.data_version,
            input_data=input_json,
            result_data=result_json,
            eval_value=str(result.detail.eval_value),
            request_id=rid,
            idempotency_key=key,
            actor_role=principal.role,
            audit_detail={
                "eval_value": str(result.detail.eval_value),
                "engine_version": result.engine_version,
                "data_version": result.data_version,
                "warnings": [w.code for w in result.warnings],
                "requires_confirmation": result.requires_confirmation,
            },
        )
        row = db.get_evaluation(request.app.state.db_path, ev_id)
        payload = {
            "id": ev_id,
            "status": "draft",
            "created_by": principal.user_id,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "engine_version": result.engine_version,
            "data_version": result.data_version,
            "eval_value": str(result.detail.eval_value),
            "input": input_json,
            "result": result_json,
            "request_id": rid,
            "audit_id": audit_id,
        }
        headers: dict[str, str] = {}
        if key and request_hash:
            try:
                db.save_idempotency(
                    request.app.state.db_path, tenant_id=principal.tenant_id, endpoint=endpoint,
                    key=key, request_hash=request_hash, status_code=201, response=payload,
                )
            except IdempotencyUnavailable:
                headers["X-Idempotency-Degraded"] = "true"
        return JSONResponse(status_code=201, content=payload, headers=headers)

    @app.get("/api/v1/evaluations")
    def list_evaluations(
        request: Request,
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(get_principal),
    ):
        can_tenant = has_permission(principal, "eval:read:tenant")
        can_own = has_permission(principal, "eval:read:own")
        if not (can_tenant or can_own):
            record_denial(
                request, principal, action="evaluation.list", resource_type="endpoint",
                resource_id=request.url.path, reason="missing_permission",
            )
            raise HTTPException(status_code=403, detail="当前角色无评估记录查看权限")
        rows, total = db.list_evaluations(
            request.app.state.db_path, principal.tenant_id,
            None if can_tenant else principal.user_id, limit, offset,
        )
        items = [
            {
                "id": r["id"], "status": r["status"], "created_by": r["created_by"],
                "created_at": r["created_at"], "updated_at": r["updated_at"],
                "engine_version": r["engine_version"], "data_version": r["data_version"],
                "eval_value": str(r["eval_value"]),
            }
            for r in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @app.get("/api/v1/evaluations/{ev_id}")
    def get_evaluation(
        ev_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),
    ):
        row = db.get_evaluation(request.app.state.db_path, ev_id)
        if row is None:
            raise HTTPException(status_code=404, detail="评估记录不存在")
        if row["tenant_id"] != principal.tenant_id:
            alerts.emit_alert(
                request.app.state.db_path,
                alert_type="CROSS_TENANT_ACCESS",
                severity="high",
                tenant_id=row["tenant_id"],
                actor_id=principal.user_id,
                actor_role=principal.role,
                request_id=request.state.request_id,
                resource_type="evaluation",
                resource_id=ev_id,
                detail={"action": "evaluation.read", "actor_tenant": principal.tenant_id, "resource_tenant": row["tenant_id"]},
            )
            raise HTTPException(status_code=404, detail="评估记录不存在")
        if not has_permission(principal, "eval:read:tenant"):
            if not (has_permission(principal, "eval:read:own") and row["created_by"] == principal.user_id):
                record_denial(
                    request, principal, action="evaluation.read", resource_type="evaluation",
                    resource_id=ev_id, reason="not_owner",
                )
                raise HTTPException(status_code=403, detail="无权访问他人的评估记录")
        return {
            "id": row["id"], "status": row["status"], "created_by": row["created_by"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "engine_version": row["engine_version"], "data_version": row["data_version"],
            "eval_value": str(row["eval_value"]),
            "input": json.loads(row["input_json"]), "result": json.loads(row["result_json"]),
            "request_id": row["request_id"],
        }

    @app.post("/api/v1/evaluations/{ev_id}/confirm")
    def confirm_evaluation(
        ev_id: str,
        request: Request,
        principal: Principal = Depends(require_permission("eval:review", "evaluation.confirm")),
    ):
        row = db.get_evaluation(request.app.state.db_path, ev_id)
        if row is None:
            raise HTTPException(status_code=404, detail="评估记录不存在")
        if row["tenant_id"] != principal.tenant_id:
            alerts.emit_alert(
                request.app.state.db_path,
                alert_type="CROSS_TENANT_ACCESS",
                severity="high",
                tenant_id=row["tenant_id"],
                actor_id=principal.user_id,
                actor_role=principal.role,
                request_id=request.state.request_id,
                resource_type="evaluation",
                resource_id=ev_id,
                detail={"action": "evaluation.confirm", "actor_tenant": principal.tenant_id, "resource_tenant": row["tenant_id"]},
            )
            raise HTTPException(status_code=404, detail="评估记录不存在")
        if row["status"] == "confirmed":
            raise HTTPException(status_code=409, detail="该评估记录已复核确认，不能重复确认")
        if row["status"] != "draft":
            raise HTTPException(status_code=409, detail=f"当前状态 {row['status']} 不可确认")
        rid = request.state.request_id
        try:
            updated_at, audit_id, _ = db.confirm_evaluation_atomic(
                request.app.state.db_path, ev_id=ev_id, tenant_id=principal.tenant_id,
                actor_id=principal.user_id, actor_role=principal.role, request_id=rid,
            )
        except sqlite3.IntegrityError:
            # 并发下状态已被他人改成非 draft：状态流转与审计整体回滚
            raise HTTPException(status_code=409, detail="该评估记录状态已变更，不能重复确认") from None
        return {"id": ev_id, "status": "confirmed", "updated_at": updated_at, "request_id": rid, "audit_id": audit_id}

    # ------------------------------ 审计与数据质量 ------------------------------ #
    @app.get("/api/v1/audit-logs")
    def audit_logs(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(require_permission("audit:read", "audit.read")),
    ):
        rows, total = db.list_audit_logs(request.app.state.db_path, principal.tenant_id, limit, offset)
        chain = db.verify_audit_chain(request.app.state.db_path)
        return {
            "items": [db.audit_row_to_dict(r) for r in rows],
            "total": total, "limit": limit, "offset": offset,
            "chain": chain,
        }

    @app.get("/api/v1/dq/issues")
    def dq_issues(
        request: Request,
        severity: Optional[str] = Query(None),
        limit: int = Query(100, ge=1, le=500),
        principal: Principal = Depends(require_permission("dq:read", "dq.read")),
    ):
        path = config.clean_dir() / "dq_issues.json"
        if request.app.state.clean_dir:
            from pathlib import Path

            path = Path(request.app.state.clean_dir) / "dq_issues.json"
        if not path.exists():
            return {"available": False, "summary": {}, "total_filtered": 0, "issues": []}
        doc = json.loads(path.read_text(encoding="utf-8"))
        issues = doc.get("issues", [])
        if severity:
            issues = [i for i in issues if i.get("severity") == severity]
        return {
            "available": True, "summary": doc.get("summary", {}),
            "total_filtered": len(issues), "issues": issues[:limit],
        }

    @app.get("/api/v1/alerts")
    def list_alerts(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(require_permission("alert:read", "alert.read")),
    ):
        rows, total = db.list_alerts(
            request.app.state.db_path, principal.tenant_id, limit, offset,
            include_global=principal.role in ("admin", "auditor"),
        )
        return {
            "items": [db.alert_row_to_dict(r) for r in rows],
            "total": total, "limit": limit, "offset": offset,
        }

    # ------------------------------ 前端静态资源（/ui） ------------------------------ #
    static_root = config.static_dir()
    if static_root.is_dir():
        app.mount("/ui", StaticFiles(directory=str(static_root), html=True), name="ui")

    @app.get("/", include_in_schema=False)
    def root_redirect():
        return RedirectResponse(url="/ui/")

    # ------------------------------ Agent 编排（Plan-and-Solve / ReAct / 反思 / 人工闸门） ------------------------------ #
    @app.post("/api/v1/agent/runs", status_code=201)
    def create_agent_run(
        body: AgentRunRequest,
        request: Request,
        principal: Principal = Depends(require_permission("agent:run", "agent.run")),
    ):
        endpoint = "POST /api/v1/agent/runs"
        key, request_hash, replay = _idempotency_precheck(
            request, principal, endpoint,
            _request_hash({"input": body.input, "extraction": body.extraction, "doc_text": body.doc_text}),
        )
        if replay is not None:
            return replay
        run_id = orchestrator.new_run_id()
        rid = request.state.request_id
        runtime: orchestrator.AgentRuntime = request.app.state.agent_runtime
        view = runtime.start_run(
            run_id=run_id, org_id=principal.tenant_id, user_id=principal.user_id, user_role=principal.role,
            request_id=rid, input_data=body.input, extraction=body.extraction, doc_text=body.doc_text,
        )
        payload = _agent_summary(view)
        payload["request_id"] = rid
        headers: dict[str, str] = {}
        if key and request_hash:
            try:
                db.save_idempotency(
                    request.app.state.db_path, tenant_id=principal.tenant_id, endpoint=endpoint,
                    key=key, request_hash=request_hash, status_code=201, response=payload,
                )
            except IdempotencyUnavailable:
                headers["X-Idempotency-Degraded"] = "true"
        return JSONResponse(status_code=201, content=payload, headers=headers)

    @app.get("/api/v1/agent/runs")
    def list_agent_runs_endpoint(
        request: Request,
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(get_principal),
    ):
        can_tenant = has_permission(principal, "agent:read:tenant")
        can_own = has_permission(principal, "agent:read:own")
        if not (can_tenant or can_own):
            record_denial(request, principal, action="agent.list", resource_type="endpoint",
                          resource_id=request.url.path, reason="missing_permission")
            raise HTTPException(status_code=403, detail="当前角色无 Agent 运行查看权限")
        rows, total = db.list_agent_runs(
            request.app.state.db_path, principal.tenant_id,
            None if can_tenant else principal.user_id, limit, offset,
        )
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    @app.get("/api/v1/agent/runs/{run_id}")
    def get_agent_run_endpoint(
        run_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),
    ):
        row = db.get_agent_run(request.app.state.db_path, run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Agent 运行不存在")
        if row["org_id"] != principal.tenant_id:
            alerts.emit_alert(
                request.app.state.db_path, alert_type="CROSS_TENANT_ACCESS", severity="high",
                tenant_id=row["org_id"], actor_id=principal.user_id, actor_role=principal.role,
                request_id=request.state.request_id, resource_type="agent_run", resource_id=run_id,
                detail={"action": "agent.read", "actor_tenant": principal.tenant_id, "resource_tenant": row["org_id"]},
            )
            raise HTTPException(status_code=404, detail="Agent 运行不存在")
        if not has_permission(principal, "agent:read:tenant"):
            if not (has_permission(principal, "agent:read:own") and row["user_id"] == principal.user_id):
                record_denial(request, principal, action="agent.read", resource_type="agent_run",
                              resource_id=run_id, reason="not_owner")
                raise HTTPException(status_code=403, detail="无权查看他人的 Agent 运行")
        view = request.app.state.agent_runtime.view(run_id)
        payload = _agent_summary(view)
        payload["request_id"] = request.state.request_id
        payload["detail"] = {
            "steps": view["steps"], "reflections": view["reflections"],
            "plan_snapshots": view["plan_snapshots"], "report": view["report"],
        }
        return payload

    @app.post("/api/v1/agent/runs/{run_id}/resume")
    def resume_agent_run_endpoint(
        run_id: str,
        request: Request,
        body: AgentResumeRequest | None = None,
        principal: Principal = Depends(get_principal),
    ):
        row = db.get_agent_run(request.app.state.db_path, run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Agent 运行不存在")
        if row["org_id"] != principal.tenant_id:
            alerts.emit_alert(
                request.app.state.db_path, alert_type="CROSS_TENANT_ACCESS", severity="high",
                tenant_id=row["org_id"], actor_id=principal.user_id, actor_role=principal.role,
                request_id=request.state.request_id, resource_type="agent_run", resource_id=run_id,
                detail={"action": "agent.resume", "actor_tenant": principal.tenant_id, "resource_tenant": row["org_id"]},
            )
            raise HTTPException(status_code=404, detail="Agent 运行不存在")
        can_decide = (
            has_permission(principal, "eval:review") or has_permission(principal, "eval:approve")
            or has_permission(principal, "agent:read:tenant") or row["user_id"] == principal.user_id
        )
        if not can_decide:
            record_denial(request, principal, action="agent.resume", resource_type="agent_run",
                          resource_id=run_id, reason="missing_permission")
            raise HTTPException(status_code=403, detail="当前角色无权恢复/裁决该 Agent 运行")
        dec = body or AgentResumeRequest()
        decision = {
            "decision": dec.decision, "comment": dec.comment,
            "decided_by": principal.user_id, "decided_role": principal.role,
            "request_id": request.state.request_id,
        }
        runtime = request.app.state.agent_runtime
        try:
            view = runtime.resume_run(run_id, decision=decision)
        except orchestrator.RunStateError as exc:
            raise HTTPException(status_code=409, detail=exc.message) from None
        payload = _agent_summary(view)
        payload["request_id"] = request.state.request_id
        return payload

    # ------------------------------ 报告下载与工具调用审计 ------------------------------ #
    @app.get("/api/v1/outbox")
    def list_outbox_endpoint(
        request: Request,
        status: str | None = Query(default=None, pattern="^(pending|done|dead)$"),
        principal: Principal = Depends(require_permission("audit:read", "audit.read")),
    ):
        items = db.list_outbox(request.app.state.db_path, status=status)
        return {"items": items, "total": len(items), "stats": reporting.outbox_stats(request.app.state.db_path),
                "request_id": request.state.request_id}

    @app.get("/api/v1/dead-letters")
    def list_dead_letters_endpoint(
        request: Request,
        principal: Principal = Depends(require_permission("audit:read", "audit.read")),
    ):
        items = db.list_dead_letters(request.app.state.db_path)
        return {"items": items, "total": len(items), "stats": reporting.outbox_stats(request.app.state.db_path),
                "request_id": request.state.request_id}

    @app.post("/api/v1/dead-letters/{dead_letter_id}/replay")
    def replay_dead_letter_endpoint(
        dead_letter_id: int,
        request: Request,
        principal: Principal = Depends(require_permission("dead_letter:replay", "dead_letter.replay")),
    ):
        """死信重放（P1-8）：仅 admin 可执行；失败返回 502 并保留死信与 last_replay_error。"""
        dl = db.get_dead_letter(request.app.state.db_path, dead_letter_id)
        if dl is None:
            raise HTTPException(status_code=404, detail="死信记录不存在")
        payload = dl.get("payload") or {}
        rep = db.get_report(request.app.state.db_path, payload.get("report_id") or "")
        if rep is not None and rep.get("tenant_id") != principal.tenant_id:
            alerts.emit_alert(
                request.app.state.db_path, alert_type="CROSS_TENANT_ACCESS", severity="high",
                tenant_id=rep.get("tenant_id"), actor_id=principal.user_id, actor_role=principal.role,
                request_id=request.state.request_id, resource_type="dead_letter", resource_id=str(dead_letter_id),
                detail={"action": "dead_letter.replay", "actor_tenant": principal.tenant_id, "resource_tenant": rep.get("tenant_id")},
            )
            raise HTTPException(status_code=404, detail="死信记录不存在")
        try:
            out = reporting.replay_dead_letter(request.app.state.db_path, dead_letter_id)
        except reporting.DeadLetterReplayError as exc:
            try:
                db.append_audit(
                    request.app.state.db_path, request_id=request.state.request_id, tenant_id=principal.tenant_id,
                    actor_id=principal.user_id, actor_role=principal.role, action="dead_letter.replay",
                    resource_type="dead_letter", resource_id=str(dead_letter_id), outcome="denied",
                    detail={"code": exc.code, "message": exc.message[:200], "source": dl.get("source")},
                )
            except Exception:  # pragma: no cover
                pass
            if exc.status_code >= 500:
                alerts.emit_alert(
                    request.app.state.db_path, alert_type="DEAD_LETTER_REPLAY_FAILED", severity="high",
                    tenant_id=principal.tenant_id, actor_id=principal.user_id, actor_role=principal.role,
                    request_id=request.state.request_id, resource_type="dead_letter", resource_id=str(dead_letter_id),
                    detail={"code": exc.code, "error": exc.message[:200], "source": dl.get("source")},
                )
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
        db.append_audit(
            request.app.state.db_path, request_id=request.state.request_id, tenant_id=principal.tenant_id,
            actor_id=principal.user_id, actor_role=principal.role, action="dead_letter.replay",
            resource_type="dead_letter", resource_id=str(dead_letter_id), outcome="success",
            detail={"report_id": out.get("report_id"), "sha256": out.get("sha256"), "source": dl.get("source")},
        )
        out["request_id"] = request.state.request_id
        return out

    @app.get("/api/v1/reports/{report_id}/download")
    def download_report(
        report_id: str,
        request: Request,
        principal: Principal = Depends(get_principal),
    ):
        report = db.get_report(request.app.state.db_path, report_id)
        if report is None:
            raise HTTPException(status_code=404, detail="报告不存在")
        if report["tenant_id"] != principal.tenant_id:
            alerts.emit_alert(
                request.app.state.db_path, alert_type="CROSS_TENANT_ACCESS", severity="high",
                tenant_id=report["tenant_id"], actor_id=principal.user_id, actor_role=principal.role,
                request_id=request.state.request_id, resource_type="report", resource_id=report_id,
                detail={"action": "report.download", "actor_tenant": principal.tenant_id, "resource_tenant": report["tenant_id"]},
            )
            raise HTTPException(status_code=404, detail="报告不存在")
        allowed = has_permission(principal, "report:read") or (
            has_permission(principal, "report:read:own") and report["created_by"] == principal.user_id
        )
        if not allowed:
            record_denial(request, principal, action="report.download", resource_type="report",
                          resource_id=report_id, reason="not_owner")
            raise HTTPException(status_code=403, detail="无权下载该报告")
        content = report.get("content") or reporting.read_report_file(report_id)
        if not content:
            try:
                content = reporting.read_report_object(report_id)
            except Exception:  # noqa: BLE001 - 对象存储读取失败时走 404 语义，不泄露内部错误
                content = None
        if not content:
            raise HTTPException(status_code=404, detail=f"报告内容不可用（状态：{report['status']}，错误：{report.get('error')}）")
        return HTMLResponse(
            content=content, media_type="text/html; charset=utf-8",
            headers={
                "Content-Disposition": f'inline; filename="{report_id}.html"',
                "X-Report-Sha256": report.get("sha256") or "",
                "X-Report-Status": report.get("status") or "",
            },
        )

    @app.get("/api/v1/tool-calls")
    def list_tool_calls_endpoint(
        request: Request,
        run_id: Optional[str] = Query(None),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(require_permission("tool_call:read", "tool_call.read")),
    ):
        rows, total = db.list_tool_calls(
            request.app.state.db_path, principal.tenant_id, limit, offset, run_id=run_id,
        )
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    # ------------------------------ 参数发布审批流（P2：草稿 → 第二人复核 → 生效） ------------------------------ #
    @app.post("/api/v1/param-releases", status_code=201)
    def create_param_release_endpoint(
        body: ParamReleaseRequest,
        request: Request,
        principal: Principal = Depends(require_permission("param:publish", "param.publish")),
    ):
        release_id = "pr_" + uuid.uuid4().hex[:12]
        # 审计先写（fail-closed）：审计链不可写则拒绝创建发布单
        db.append_audit(
            request.app.state.db_path, request_id=request.state.request_id, tenant_id=principal.tenant_id,
            actor_id=principal.user_id, actor_role=principal.role, action="param.release.create",
            resource_type="param_release", resource_id=release_id, outcome="success",
            detail={"data_version": body.data_version, "note": body.note[:120]},
        )
        db.insert_param_release(
            request.app.state.db_path, release_id=release_id, tenant_id=principal.tenant_id,
            data_version=body.data_version, payload=body.payload, note=body.note, created_by=principal.user_id,
            effective_from=body.effective_from, effective_until=body.effective_until,
        )
        row = db.get_param_release(request.app.state.db_path, release_id)
        row["requires_second_approver"] = True
        return JSONResponse(status_code=201, content=row)

    @app.get("/api/v1/param-releases")
    def list_param_releases_endpoint(
        request: Request,
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0),
        principal: Principal = Depends(require_permission("param:query", "param.list")),
    ):
        db.expire_param_releases(request.app.state.db_path)
        rows, total = db.list_param_releases(
            request.app.state.db_path, principal.tenant_id, limit=limit, offset=offset,
        )
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    @app.get("/api/v1/param-releases/active")
    def active_param_release_endpoint(
        request: Request,
        month: str | None = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
        principal: Principal = Depends(require_permission("param:query", "param.list")),
    ):
        db.expire_param_releases(request.app.state.db_path)
        row = db.get_active_param_release(request.app.state.db_path, principal.tenant_id, month=month)
        return {"item": row, "month": month, "request_id": request.state.request_id}

    @app.get("/api/v1/param-releases/{release_id}")
    def get_param_release_endpoint(
        release_id: str,
        request: Request,
        principal: Principal = Depends(require_permission("param:query", "param.list")),
    ):
        row = db.get_param_release(request.app.state.db_path, release_id)
        if row is None or row["tenant_id"] != principal.tenant_id:
            raise HTTPException(status_code=404, detail="参数发布单不存在")
        row["requires_second_approver"] = row.get("status") == "draft"
        return row

    @app.post("/api/v1/param-releases/{release_id}/approve")
    def approve_param_release_endpoint(
        release_id: str,
        request: Request,
        body: ParamReleaseDecisionRequest | None = None,
        principal: Principal = Depends(require_permission("param:approve", "param.approve")),
    ):
        row = db.get_param_release(request.app.state.db_path, release_id)
        if row is None or row["tenant_id"] != principal.tenant_id:
            raise HTTPException(status_code=404, detail="参数发布单不存在")
        try:
            status = db.approve_param_release(
                request.app.state.db_path, release_id, approver_id=principal.user_id, approver_role=principal.role,
            )
        except sqlite3.IntegrityError as exc:
            reason = str(exc)
            db.append_audit(
                request.app.state.db_path, request_id=request.state.request_id, tenant_id=principal.tenant_id,
                actor_id=principal.user_id, actor_role=principal.role, action="param.release.approve",
                resource_type="param_release", resource_id=release_id, outcome="denied",
                detail={"reason": reason, "created_by": row.get("created_by")},
            )
            if "self_approval" in reason:
                alerts.emit_alert(
                    request.app.state.db_path, alert_type="SELF_APPROVAL_FORBIDDEN", severity="medium",
                    tenant_id=principal.tenant_id, actor_id=principal.user_id, actor_role=principal.role,
                    request_id=request.state.request_id, resource_type="param_release", resource_id=release_id,
                    detail={"created_by": row.get("created_by"), "approver": principal.user_id},
                )
            msg = "创建人不能批准自己提交的参数发布（需第二人复核）" if "self_approval" in reason else "当前状态不可批准（非 draft）"
            raise HTTPException(status_code=409, detail=msg) from None
        db.append_audit(
            request.app.state.db_path, request_id=request.state.request_id, tenant_id=principal.tenant_id,
            actor_id=principal.user_id, actor_role=principal.role, action="param.release.approve",
            resource_type="param_release", resource_id=release_id, outcome="success",
            detail={"status": status, "created_by": row.get("created_by")},
        )
        # P1-6 发布闭环：effective 后自动生成候选 → DQ 严格门禁 → 黄金用例重生成/对齐 → 差异报告
        pipeline_result = param_pipeline.run_release_pipeline(request.app.state.db_path, release_id)
        report = pipeline_result["report"]
        final_status = pipeline_result["status"]
        golden = report.get("golden") or {}
        dq = report.get("dq") or {}
        gate_summary = {
            "passed": bool(report.get("passed")),
            "status": final_status,
            "dq": {"passed": dq.get("passed"), "high_unwaived_issues": dq.get("high_unwaived_issues", 0),
                   "unwaived_issues": dq.get("unwaived_issues", 0)},
            "golden": {"passed": golden.get("passed"), "aligned": golden.get("aligned"), "total": golden.get("total"),
                       "changed_vs_baseline_count": golden.get("changed_vs_baseline_count"),
                       "changed_vs_baseline": (golden.get("changed_vs_baseline") or [])[:10]},
            "candidate_path": report.get("candidate_path"),
            "candidate_sha256": report.get("candidate_sha256"),
            "error": report.get("error"),
            "report_path": f"var/param_candidates/{release_id}/release_report.json",
        }
        try:
            db.append_audit(
                request.app.state.db_path, request_id=request.state.request_id, tenant_id=principal.tenant_id,
                actor_id=principal.user_id, actor_role=principal.role, action="param.release.gate",
                resource_type="param_release", resource_id=release_id,
                outcome="success" if report.get("passed") else "failure",
                detail={"status": final_status, "data_version": row.get("data_version"),
                        "dq_high": dq.get("high_unwaived_issues", 0), "golden_aligned": golden.get("aligned"),
                        "golden_total": golden.get("total"), "changed": golden.get("changed_vs_baseline_count")},
            )
        except Exception:  # pragma: no cover - 审计失败不改变已生效/已失败判定
            pass
        return {"id": release_id, "status": final_status, "approved_by": principal.user_id,
                "note": (body or ParamReleaseDecisionRequest()).note, "gate": gate_summary}

    @app.post("/api/v1/param-releases/{release_id}/revoke")
    def revoke_param_release_endpoint(
        release_id: str,
        request: Request,
        body: ParamReleaseRevokeRequest | None = None,
        principal: Principal = Depends(require_permission("param:approve", "param.revoke")),
    ):
        row = db.get_param_release(request.app.state.db_path, release_id)
        if row is None or row["tenant_id"] != principal.tenant_id:
            raise HTTPException(status_code=404, detail="参数发布单不存在")
        reason = (body or ParamReleaseRevokeRequest()).reason
        try:
            status = db.revoke_param_release(request.app.state.db_path, release_id, revoked_by=principal.user_id, reason=reason)
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="当前状态不可撤回（仅 effective 可撤回）") from None
        db.append_audit(
            request.app.state.db_path, request_id=request.state.request_id, tenant_id=principal.tenant_id,
            actor_id=principal.user_id, actor_role=principal.role, action="param.release.revoke",
            resource_type="param_release", resource_id=release_id, outcome="success",
            detail={"status": status, "reason": reason[:120], "data_version": row.get("data_version")},
        )
        return {"id": release_id, "status": status, "revoked_by": principal.user_id, "reason": reason}

    @app.post("/api/v1/param-releases/{release_id}/reject")
    def reject_param_release_endpoint(
        release_id: str,
        request: Request,
        body: ParamReleaseDecisionRequest | None = None,
        principal: Principal = Depends(require_permission("param:approve", "param.approve")),
    ):
        row = db.get_param_release(request.app.state.db_path, release_id)
        if row is None or row["tenant_id"] != principal.tenant_id:
            raise HTTPException(status_code=404, detail="参数发布单不存在")
        try:
            status = db.reject_param_release(
                request.app.state.db_path, release_id, approver_id=principal.user_id, approver_role=principal.role,
                note=(body or ParamReleaseDecisionRequest()).note,
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail="当前状态不可驳回（非 draft）") from None
        db.append_audit(
            request.app.state.db_path, request_id=request.state.request_id, tenant_id=principal.tenant_id,
            actor_id=principal.user_id, actor_role=principal.role, action="param.release.reject",
            resource_type="param_release", resource_id=release_id, outcome="success",
            detail={"status": status, "note": ((body or ParamReleaseDecisionRequest()).note or "")[:120]},
        )
        return {"id": release_id, "status": status, "approved_by": principal.user_id}

    return app


app = create_app()